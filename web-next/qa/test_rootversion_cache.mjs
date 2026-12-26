/*
 * Root-version cache isolation regressions (synthetic fixtures only).
 * Covers Home geometry cache, Home stats/feature race ordering and missing-root
 * safety, Atlas per-province batch cache ordering/root-switch paths,
 * geo.buildScene geometryVersion, static wiring, and .rev:N cache compatibility.
 * Run: node --test qa/test_rootversion_cache.mjs
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { maritimePaths, maritimeSegments } from '../src/atlas/maritime.js';
import { resolveUnitSummaryView } from '../src/atlas/unitCategorySummary.js';
import { fileURLToPath } from 'node:url';
import { buildScene } from '../src/atlas/geo.js';
import { requestNativeImmutable } from '../src/atlas/immutable-fullscope-cache.js';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = 'a'.repeat(64);
const ROOT2 = 'b'.repeat(64);
const revOf = (root) => `${root}.${'c'.repeat(64)}.${'d'.repeat(64)}.${'e'.repeat(64)}.${'1999'}.province.all.rev:0`;

function deferred() {
  let resolve;
  const promise = new Promise((r) => { resolve = r; });
  return { promise, resolve };
}

function waitFor(predicate, label = 'condition', timeoutMs = 1500) {
  const deadline = Date.now() + timeoutMs;
  return new Promise((resolve, reject) => {
    const tick = () => {
      if (predicate()) return resolve();
      if (Date.now() > deadline) return reject(new Error(`Timed out waiting for ${label}`));
      setTimeout(tick, 2);
    };
    tick();
  });
}

function makeCounts(year, rootVersion) {
  return {
    ok: true, year: Number(year), rootVersion,
    province: 1, prefecture: 0, county: 1, total: 2,
    catalogueOnly: { province: 0, prefecture: 0, county: 0, total: 0 },
    scope000000: { province: 0, prefecture: 0, county: 0, total: 0 },
  };
}

function homeFeature(year, shapeRoot) {
  const east = shapeRoot === ROOT2 ? 119 : 117;
  return {
    type: 'Feature',
    properties: {
      featureId: `prov-${shapeRoot === ROOT2 ? 'b' : 'a'}`,
      code: '110000', name: `合成省-${shapeRoot === ROOT2 ? 'B' : 'A'}`,
      level: 'province', provinceCode: '110000', provinceName: '合成省',
      year, kind: '省',
    },
    geometry: {
      type: 'Polygon',
      coordinates: [[[115, 39], [east, 39], [east, 41], [115, 41], [115, 39]]],
    },
  };
}

function createHome(server, options = {}) {
  const source = fs.readFileSync(new URL('../src/views/Home.vue', import.meta.url), 'utf8');
  const scriptMatch = source.match(/<script setup>([\s\S]*?)<\/script>/);
  assert.ok(scriptMatch, 'Home.vue missing script setup');
  const script = scriptMatch[1].replace(/^import[\s\S]*?from\s+['"][^'"]+['"];?[ \t]*$/gm, '');
  const ref = (value) => ({ value });
  const computed = (fn) => ({ get value() { return fn(); } });
  const fetches = [];
  const lifecycle = { mounted: [], unmounted: [] };
  const resolveRoot = (option, year) => {
    if (typeof option === 'function') return option(year);
    if (option !== undefined) return option;
    return server.root;
  };
  const host = {
    ref, computed,
    maritimePaths, maritimeSegments, resolveUnitSummaryView,
    watch: () => {},
    onMounted: (fn) => lifecycle.mounted.push(fn),
    onBeforeUnmount: (fn) => lifecycle.unmounted.push(fn),
    AbortController,
    setTimeout, clearTimeout, console, URL, URLSearchParams,
    fetchNativeLevelCounts: async (value) => {
      const year = Number(value);
      const root = resolveRoot(options.countsRoot, year);
      const result = makeCounts(year, root || '');
      if (!root) delete result.rootVersion;
      fetches.push(`counts:${year}:${root || 'missing'}`);
      if (typeof options.countsHook === 'function') {
        return await options.countsHook({ year, root, result });
      }
      return result;
    },
    fetch: async (url, init = {}) => {
      const u = new URL(url, 'http://localhost');
      fetches.push(`${u.pathname}${u.search}`);
      if (u.pathname === '/api/files') {
        return {
          ok: true,
          headers: { get: (name) => (String(name).toLowerCase() === 'x-ctamap-precision' ? 'native' : '') },
          async json() {
            return { precision: 'native', files: [], scope: { availableYears: [1999] } };
          },
        };
      }
      if (u.pathname === '/api/features') {
        const year = Number(u.searchParams.get('year'));
        const root = resolveRoot(options.featureRoot, year);
        const shapeRoot = root || ROOT2;
        const payload = {
          type: 'FeatureCollection',
          features: [homeFeature(year, shapeRoot)],
        };
        if (root) payload.rootVersion = root;
        if (typeof options.featuresHook === 'function') {
          await options.featuresHook({ year, root, payload, init });
        }
        if (init.signal?.aborted) {
          const abort = new Error('aborted');
          abort.name = 'AbortError';
          throw abort;
        }
        return {
          ok: true,
          headers: {
            get: (name) => (String(name).toLowerCase() === 'x-ctamap-root-version' ? (root || '') : ''),
          },
          async json() { return payload; },
        };
      }
      throw new Error(`unexpected fetch ${u.pathname}${u.search}`);
    },
  };
  host.__lifecycle = lifecycle;
  const context = vm.createContext(host);
  const expose = `\n;globalThis.__home = {
    loadYear,
    state: { year, features, loading, error, stats, statsLoading, statsError },
    helpers: {
      activeRootVersion: () => (typeof activeRootVersion === 'string' ? activeRootVersion : ''),
      cacheKeys: () => [...cache.keys()],
      cacheSize: () => cache.size,
    },
  };`;
  vm.runInContext(script + expose, context, { filename: 'Home.vue#script-setup' });
  return { api: context.__home, state: context.__home.state, fetches };
}

test('Home same request: stats(A) before feature(B) never mixes old-root stats with new-root geometry', async () => {
  const server = { root: ROOT };
  const countsGate = deferred();
  const featureGate = deferred();
  const home = createHome(server, {
    countsRoot: ROOT,
    featureRoot: ROOT2,
    countsHook: async ({ result }) => {
      await countsGate.promise;
      return result;
    },
    featuresHook: async () => {
      await featureGate.promise;
    },
  });
  const loading = home.api.loadYear(1999);
  await waitFor(() => home.fetches.some((e) => e.startsWith('counts:')), 'counts request started');
  countsGate.resolve();
  await waitFor(() => home.state.stats.value?.rootVersion === ROOT, 'stats A committed');
  assert.equal(home.api.helpers.activeRootVersion(), ROOT);
  featureGate.resolve();
  await loading;
  await waitFor(() => !home.state.loading.value, 'Home load settled');
  assert.equal(home.state.features.value.length, 0, 'conflicting stats/feature roots must fail closed');
  assert.equal(home.state.stats.value, null, 'stats A must not mix with feature B');
  assert.equal(home.state.statsError.value, true);
  assert.equal(home.api.helpers.activeRootVersion(), '', 'conflicting roots must not bind either root');
  assert.deepEqual([...home.api.helpers.cacheKeys()], [], 'conflicting roots must not cache geometry');
  assert.ok(home.state.error.value, 'conflicting roots must surface an error');
});

test('Home same request: late stats(A) after feature(B) cannot switch component back to old root or mix stats', async () => {
  const server = { root: ROOT };
  const countsGate = deferred();
  const home = createHome(server, {
    countsRoot: ROOT,
    featureRoot: ROOT2,
    countsHook: async ({ result }) => {
      await countsGate.promise;
      return result;
    },
  });
  const loading = home.api.loadYear(1999);
  await waitFor(() => home.state.features.value[0]?.name === '合成省-B', 'feature B committed');
  assert.equal(home.api.helpers.activeRootVersion(), ROOT2);
  countsGate.resolve();
  await loading;
  await waitFor(() => !home.state.statsLoading.value, 'late stats settled');
  assert.equal(home.state.features.value[0].name, '合成省-B');
  assert.equal(home.state.stats.value, null, 'late stats A must not mix with feature B');
  assert.equal(home.state.statsError.value, true);
  assert.equal(home.api.helpers.activeRootVersion(), ROOT2, 'late stats A must not switch root back');
  assert.deepEqual([...home.api.helpers.cacheKeys()], [`${ROOT2}|1999`]);
});

test('Home missing root: stale old-root cache/stats are never reused or tagged for unverified geometry', async () => {
  for (const statsFirst of [true, false]) {
    const server = { root: ROOT };
    const countsGate = deferred();
    const featureGate = deferred();
    const home = createHome(server, {
      countsRoot: () => ROOT,
      featureRoot: (year) => (year === 1999 ? ROOT : null),
      countsHook: async ({ year, result }) => {
        if (!statsFirst && year === 2000) await countsGate.promise;
        return result;
      },
      featuresHook: async ({ year }) => {
        if (statsFirst && year === 2000) await featureGate.promise;
      },
    });

    // Seed old-root cache first through a normal verified load.
    await home.api.loadYear(1999);
    await waitFor(() => !home.state.loading.value, 'seed load');
    assert.deepEqual([...home.api.helpers.cacheKeys()], [`${ROOT}|1999`]);
    assert.equal(home.api.helpers.activeRootVersion(), ROOT);

    // Now a rootless feature response must not reuse/tag old root A cache or stats.
    home.state.year.value = 2000;
    const pending = home.api.loadYear(2000);
    if (statsFirst) {
      await waitFor(() => home.state.stats.value?.rootVersion === ROOT, 'stats A committed before rootless feature');
      featureGate.resolve();
    } else {
      await waitFor(() => home.fetches.filter((e) => e.startsWith('/api/features')).length >= 2, 'rootless feature fetch started');
      await new Promise((r) => setTimeout(r, 5));
      countsGate.resolve();
    }
    await pending;
    await waitFor(() => !home.state.loading.value && !home.state.statsLoading.value, 'rootless load settled');
    assert.equal(home.state.features.value[0].name, '合成省-B');
    assert.equal(home.api.helpers.activeRootVersion(), '', 'missing root must clear active root');
    assert.equal(home.state.stats.value?.rootVersion, ROOT, 'returned stats retain their own root label');
    assert.equal(home.api.helpers.cacheSize(), 0, 'old-root cache must be cleared when geometry root is unverified');
  }
});

test('Home missing stats root never labels stats with old root while geometry has a verified root', async () => {
  const server = { root: ROOT };
  const countsGate = deferred();
  const featureGate = deferred();
  const home = createHome(server, {
    countsRoot: (year) => (year === 1999 ? ROOT : null),
    featureRoot: ROOT,
    countsHook: async ({ year, result }) => {
      if (year === 2000) await countsGate.promise;
      return result;
    },
    featuresHook: async ({ year }) => {
      if (year === 2000) await featureGate.promise;
    },
  });
  // Seed old-root cache/stats.
  await home.api.loadYear(1999);
  await waitFor(() => !home.state.loading.value, 'seed load');
  assert.equal(home.state.stats.value?.rootVersion, ROOT);
  // New request: geometry root verified A, stats response has no rootVersion.
  const pending = home.api.loadYear(2000);
  await waitFor(() => home.fetches.some((e) => e.startsWith('counts:2000')), 'rootless stats started');
  featureGate.resolve();
  await waitFor(() => home.state.features.value[0]?.name === '合成省-A', 'geometry A committed');
  countsGate.resolve();
  await pending;
  await waitFor(() => !home.state.statsLoading.value, 'rootless stats settled');
  assert.equal(home.state.features.value[0].name, '合成省-A');
  assert.equal(home.state.stats.value, null, 'rootless stats must not reuse old root label');
  assert.equal(home.state.statsError.value, true);
});

test('Home /api/features passes AbortSignal and aborts in-flight geometry on year switch', async () => {
  const server = { root: ROOT };
  const gate = deferred();
  let started = false;
  let signalSeen = null;
  const home = createHome(server, {
    featuresHook: async ({ year, init }) => {
      if (year === 1999) {
        started = true;
        signalSeen = init?.signal || null;
        await gate.promise;
      }
    },
  });
  home.state.year.value = 1999;
  const oldLoad = home.api.loadYear(1999);
  await waitFor(() => started, 'Home 1999 geometry fetch started');
  assert.ok(signalSeen, 'Home geometry fetch must receive an AbortSignal');
  assert.equal(signalSeen.aborted, false);
  server.root = ROOT2;
  home.state.year.value = 2000;
  await home.api.loadYear(2000);
  await waitFor(() => !home.state.loading.value, 'Home 2000 load');
  assert.equal(home.state.features.value[0].name, '合成省-B');
  assert.equal(signalSeen.aborted, true, 'year switch must abort the old geometry fetch');
  gate.resolve();
  await oldLoad;
  await new Promise((resolve) => setTimeout(resolve, 10));
  assert.equal(home.state.features.value[0].name, '合成省-B');
  assert.equal(home.state.error.value, '');
});

test('Home late old-year response cannot overwrite the current root or poison its cache', async () => {
  const server = { root: ROOT };
  let releaseOld;
  let capturedOld = false;
  const home = createHome(server, {
    featuresHook: async ({ year }) => {
      if (year === 1999) {
        capturedOld = true;
        await new Promise((resolve) => { releaseOld = resolve; });
      }
    },
  });
  const oldLoad = home.api.loadYear(1999);
  await waitFor(() => capturedOld, 'Home 1999 pending');
  server.root = ROOT2;
  home.state.year.value = 2000;
  await home.api.loadYear(2000);
  await waitFor(() => !home.state.loading.value, 'Home 2000 load');
  assert.equal(home.state.features.value[0].name, '合成省-B');
  assert.equal(home.api.helpers.activeRootVersion(), ROOT2);
  releaseOld();
  await oldLoad;
  await new Promise((resolve) => setTimeout(resolve, 10));
  assert.equal(home.state.features.value[0].name, '合成省-B');
  assert.equal(home.api.helpers.activeRootVersion(), ROOT2, 'late old-root response must not rebind cache root');
  assert.equal(home.state.year.value, 2000);
});

test('Home same-year revisit after rootVersion switch refetches geometry and never reuses old path', async () => {
  const server = { root: ROOT };
  const home = createHome(server);
  const featureFetches = (year) => home.fetches.filter((entry) => entry.startsWith(`/api/features?year=${year}`)).length;

  await home.api.loadYear(1999);
  await waitFor(() => !home.state.loading.value, 'Home 1999 first load');
  const pathA = home.state.features.value[0].path;
  assert.equal(home.state.features.value[0].name, '合成省-A');
  assert.equal(featureFetches(1999), 1);

  home.state.year.value = 2000;
  await home.api.loadYear(2000);
  await waitFor(() => !home.state.loading.value, 'Home 2000 load');
  assert.equal(featureFetches(2000), 1);

  // Same root/year revisit still reuses the component geometry cache.
  home.state.year.value = 1999;
  await home.api.loadYear(1999);
  await waitFor(() => !home.state.loading.value, 'Home 1999 same-root revisit');
  assert.equal(home.state.features.value[0].path, pathA);
  assert.equal(featureFetches(1999), 1);

  // New composite rootVersion (targeted geometry patch) must not reuse old path.
  server.root = ROOT2;
  home.state.year.value = 2000;
  await home.api.loadYear(2000);
  await waitFor(() => !home.state.loading.value, 'Home 2000 after root switch');
  assert.equal(home.state.features.value[0].name, '合成省-B');
  assert.notEqual(home.state.features.value[0].path, pathA);
  assert.equal(featureFetches(2000), 2);

  home.state.year.value = 1999;
  await home.api.loadYear(1999);
  await waitFor(() => !home.state.loading.value, 'Home 1999 after root switch');
  assert.equal(home.state.features.value[0].name, '合成省-B');
  assert.notEqual(home.state.features.value[0].path, pathA);
  assert.equal(featureFetches(1999), 2);
  assert.equal(home.api.helpers.activeRootVersion(), ROOT2);
});

function atlasMeta(rootVersion) {
  return {
    ok: true, rootVersion, scope: 'native-test',
    fullCoverage: false, partial: true, previewOnly: false,
    coverage: {
      mode: 'phase', years: [1999], levels: ['province', 'prefecture', 'county'],
      provinces: ['110000', '120000', '130000'], complete: false, fullCoverage: false, notNationwide: true,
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
    featureId: props.featureId, code: props.code, name: props.name,
    level: 'county', provinceCode, provinceName: '合成省', year: 1999, kind: '县',
    properties: props,
    geometry: { type: 'Polygon', coordinates: [[[115, 39], [east, 39], [east, 41], [115, 41], [115, 39]]] },
  };
}

function nativeResult(provinceCode, rootVersion) {
  const meta = atlasMeta(rootVersion);
  return {
    year: 1999, level: 'county', province: String(provinceCode),
    features: [countyFeature(String(provinceCode), rootVersion)], precision: 'native',
    reviewedOverlay: null, catalogueOnlyIds: [], warnings: [],
    historicalReference: false, precisionNote: '', rejected: false,
    ...meta,
  };
}

function provinceFeature(provinceCode, rootVersion) {
  const code = provinceCode === 'all' ? '110000' : String(provinceCode || '110000');
  const props = {
    featureId: `province-${rootVersion === ROOT2 ? 'b' : 'a'}`,
    code, name: `合成省-${rootVersion === ROOT2 ? 'B' : 'A'}`,
    level: 'province', provinceCode: code, provinceName: '合成省', year: 1999, kind: '省',
  };
  return {
    type: 'Feature', featureId: props.featureId, code: props.code, name: props.name,
    level: 'province', provinceCode: code, provinceName: '合成省', year: 1999, kind: '省',
    properties: props,
    geometry: { type: 'Polygon', coordinates: [[[115, 39], [117, 39], [117, 41], [115, 41], [115, 39]]] },
  };
}

function provinceResult(provinceCode, rootVersion) {
  return {
    year: 1999, level: 'province', province: String(provinceCode),
    features: [provinceFeature(provinceCode, rootVersion)], precision: 'native',
    reviewedOverlay: null, catalogueOnlyIds: [], warnings: [],
    historicalReference: false, precisionNote: '', rejected: false,
    ...atlasMeta(rootVersion),
  };
}

function createAtlasBatchHarness(server, { fetchHook = null } = {}) {
  const source = fs.readFileSync(new URL('../src/views/Atlas.vue', import.meta.url), 'utf8');
  const scriptMatch = source.match(/<script setup>([\s\S]*?)<\/script>/);
  assert.ok(scriptMatch, 'Atlas.vue missing script setup');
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
    nativeAllowsCompleteScopeAll: () => true,
    qualityNotices: () => [],
    drillLevelLabel: () => '', drillReturnTarget: () => null, nextDrillLevel: () => '', normalizeDrillLevel: () => '',
    resolveDrillFeatures: (features) => ({ features: Array.isArray(features) ? features : [], binding: 'none', notice: '', frameFeature: null }),
    createParentRelationLoader: () => ({ load: async () => null, clearCache() {} }),
    buildScene: () => ({ bbox: null, items: [], pointCount: 0 }),
    project: () => [0, 0],
    geometryGate: () => false, isGeometryProposal: () => false, looksLikeGeometry: () => false, proposalFeatureId: () => '',
    fetchNativeFeatures: async (params = {}) => {
      const rec = {
        year: Number(params.year), level: String(params.level),
        province: String(params.province), root: server.root,
        forwardedRoot: params.rootVersion ?? null,
      };
      calls.push(rec);
      const base = rec.level === 'province'
        ? provinceResult(rec.province, rec.root)
        : nativeResult(rec.province, rec.root);
      if (typeof fetchHook === 'function') {
        const hooked = await fetchHook({ rec, result: base, root: rec.root });
        if (hooked) return hooked;
      }
      return base;
    },
  };
  host.__lifecycle = lifecycle;
  const context = vm.createContext(host);
  const expose = `\n;globalThis.__atlas = {
    fetchNativeProvinceBatch,
    mergeNativeBatch,
    boot,
    state: { nativeContract },
    helpers: {
      cacheKeys: () => [...nativeProvinceCache.keys()],
      cacheSize: () => nativeProvinceCache.size,
      bootRootVersion: () => (typeof bootNativeRootVersion === 'string' ? bootNativeRootVersion : ''),
    },
  };`;
  vm.runInContext(script + expose, context, { filename: 'Atlas.vue#script-setup' });
  return {
    api: context.__atlas, state: context.__atlas.state, calls,
    helpers: context.__atlas.helpers,
  };
}

async function bootAtlasBatchHarness(server, options) {
  const app = createAtlasBatchHarness(server, options);
  await app.api.boot();
  app.calls.length = 0;
  return app;
}

test('Atlas real boot meta rootVersion pins the same batch fetchNativeFeatures without manual nativeContract', async () => {
  const server = { root: ROOT };
  const app = await bootAtlasBatchHarness(server);
  assert.equal(app.helpers.bootRootVersion(), ROOT);
  assert.equal(app.state.nativeContract.value?.rootVersion, ROOT);
  const first = await app.api.fetchNativeProvinceBatch(1999, 'county', ['110000'], undefined);
  assert.equal(first.results.length, 1);
  assert.equal(app.calls.length, 1);
  assert.equal(app.calls[0].forwardedRoot, ROOT, 'batch request must explicitly pin real boot meta rootVersion');
  assert.equal(first.results[0].result.rootVersion, ROOT);
  assert.equal(first.results[0].result.features[0].name, '合成县-A');
});

test('Atlas native province batch cache is rootVersion-isolated for same year/level/province', async () => {
  const server = { root: ROOT };
  const app = await bootAtlasBatchHarness(server);

  const a1 = await app.api.fetchNativeProvinceBatch(1999, 'county', ['110000'], undefined);
  assert.equal(app.calls.length, 1);
  assert.equal(a1.results[0].result.features[0].name, '合成县-A');
  assert.equal(a1.results[0].result.rootVersion, ROOT);

  const a2 = await app.api.fetchNativeProvinceBatch(1999, 'county', ['110000'], undefined);
  assert.equal(app.calls.length, 1, 'same root must reuse component batch cache');
  assert.equal(a2.results[0].result.features[0].name, '合成县-A');

  server.root = ROOT2;
  const b1 = await app.api.fetchNativeProvinceBatch(1999, 'county', ['110000'], undefined);
  assert.equal(app.calls.length, 2, 'new root must not reuse old-root province cache');
  assert.equal(app.calls[1].forwardedRoot, ROOT2);
  assert.equal(b1.results[0].result.features[0].name, '合成县-B');
  assert.equal(b1.results[0].result.features[0].geometry.coordinates[0][1][0], 119);
  assert.deepEqual([...app.helpers.cacheKeys()], [`${ROOT2}|1999|county|110000`]);

  const b2 = await app.api.fetchNativeProvinceBatch(1999, 'county', ['110000'], undefined);
  assert.equal(app.calls.length, 2, 'new root cache should reuse only its own entry');
  assert.equal(b2.results[0].result.features[0].name, '合成县-B');

  server.root = ROOT;
  const a3 = await app.api.fetchNativeProvinceBatch(1999, 'county', ['110000'], undefined);
  assert.equal(app.calls.length, 3);
  assert.equal(a3.results[0].result.features[0].name, '合成县-A');
  assert.deepEqual([...app.helpers.cacheKeys()], [`${ROOT}|1999|county|110000`]);
});

test('Atlas all old-root cache hits surface new server root on revisit without manual nativeContract mutation', async () => {
  const server = { root: ROOT };
  const app = await bootAtlasBatchHarness(server);
  const seeded = await app.api.fetchNativeProvinceBatch(1999, 'county', ['110000', '120000'], undefined);
  assert.equal(seeded.results.length, 2);
  assert.equal(app.calls.length, 2);
  assert.ok(app.helpers.cacheKeys().every((key) => key.startsWith(`${ROOT}|`)));

  server.root = ROOT2;
  const after = await app.api.fetchNativeProvinceBatch(1999, 'county', ['110000', '120000'], undefined);
  assert.equal(after.results.length, 2);
  assert.equal(after.results.every((item) => item.result.rootVersion === ROOT2), true);
  assert.equal(after.results.every((item) => item.result.features[0].name === '合成县-B'), true);
  assert.equal(app.calls.length, 4, 'all old-root cache hits must refetch after server root switch');
  assert.equal(app.calls.slice(2).every((call) => call.forwardedRoot === ROOT2), true);
  assert.equal(app.helpers.cacheKeys().some((key) => key.startsWith(`${ROOT}|`)), false);
});

test('Atlas old-root cached hit + fresh new-root response invalidates cache before reuse (no mixed batch)', async () => {
  const server = { root: ROOT };
  const app = await bootAtlasBatchHarness(server);
  const first = await app.api.fetchNativeProvinceBatch(1999, 'county', ['110000'], undefined);
  assert.equal(first.results[0].result.features[0].name, '合成县-A');

  server.root = ROOT2;
  const next = await app.api.fetchNativeProvinceBatch(1999, 'county', ['110000', '120000'], undefined);
  assert.equal(next.results.length, 2);
  assert.equal(next.results.every((item) => item.result.rootVersion === ROOT2), true);
  assert.equal(next.results.every((item) => item.result.features[0].name === '合成县-B'), true);
  assert.doesNotThrow(() => app.api.mergeNativeBatch(next.results));
  assert.equal(app.helpers.cacheKeys().every((key) => key.startsWith(`${ROOT2}|`)), true);
});

test('Atlas mid-batch root change discards cached old-root results instead of mixing them', async () => {
  const server = { root: ROOT };
  const gate = deferred();
  let startedNew = false;
  const app = await bootAtlasBatchHarness(server, {
    fetchHook: async ({ rec, result }) => {
      if (rec.province === '120000') {
        startedNew = true;
        await gate.promise;
        return nativeResult('120000', ROOT2);
      }
      return result;
    },
  });
  const seeded = await app.api.fetchNativeProvinceBatch(1999, 'county', ['110000'], undefined);
  assert.equal(seeded.results[0].result.features[0].name, '合成县-A');
  assert.equal(app.helpers.cacheSize(), 1);

  const pending = app.api.fetchNativeProvinceBatch(1999, 'county', ['110000', '120000'], undefined);
  await waitFor(() => startedNew, 'new-root province request started');
  server.root = ROOT2;
  gate.resolve();
  const batch = await pending;
  assert.equal(batch.results.length, 1, 'batch must not return mixed old/new roots');
  assert.equal(batch.results[0].code, '120000');
  assert.equal(batch.results[0].result.rootVersion, ROOT2);
  assert.equal(batch.failed.some((item) => item.code === '110000'), true, 'old cached result must be discarded, not returned');
  assert.equal(app.helpers.cacheKeys().some((key) => key.startsWith(`${ROOT}|`)), false);
  assert.deepEqual([...app.helpers.cacheKeys()], [`${ROOT2}|1999|county|120000`]);
});

test('Atlas late old-root response after verified new root is rejected and retry uses new root', async () => {
  const server = { root: ROOT };
  const gateA = deferred();
  let startedA = false;
  let callsA = 0;
  const app = await bootAtlasBatchHarness(server, {
    fetchHook: async ({ rec, result }) => {
      if (rec.province === '110000') {
        callsA += 1;
        if (callsA === 1) {
          startedA = true;
          await gateA.promise;
          return nativeResult('110000', ROOT);
        }
        return nativeResult('110000', server.root);
      }
      if (rec.province === '120000' && callsA === 1) return nativeResult('120000', ROOT2);
      return result;
    },
  });
  const pending = app.api.fetchNativeProvinceBatch(1999, 'county', ['110000', '120000'], undefined);
  server.root = ROOT2;
  await waitFor(() => startedA && app.calls.length >= 2, 'both province requests started');
  gateA.resolve();
  const batch = await pending;
  assert.equal(batch.results.length, 1);
  assert.equal(batch.results[0].code, '120000');
  assert.equal(batch.results[0].result.rootVersion, ROOT2);
  assert.equal(batch.failed.some((item) => item.code === '110000'), true);
  assert.deepEqual([...app.helpers.cacheKeys()], [`${ROOT2}|1999|county|120000`]);

  const retry = await app.api.fetchNativeProvinceBatch(1999, 'county', ['110000', '120000'], undefined);
  assert.equal(retry.results.length, 2);
  assert.equal(retry.results.every((item) => item.result.rootVersion === ROOT2), true);
});

test('Atlas response root is validated against server meta, never guessed from response order', async () => {
  const server = { root: ROOT };
  const app = await bootAtlasBatchHarness(server, {
    fetchHook: async ({ rec, result }) => {
      if (rec.province === '120000') return nativeResult('120000', ROOT2);
      return result;
    },
  });
  const batch = await app.api.fetchNativeProvinceBatch(1999, 'county', ['110000', '120000'], undefined);
  assert.equal(batch.results.length, 1, 'spurious new-root result cannot switch batch root without meta verification');
  assert.equal(batch.results[0].code, '110000');
  assert.equal(batch.results[0].result.rootVersion, ROOT);
  assert.equal(batch.failed.some((item) => item.code === '120000'), true);
  assert.deepEqual([...app.helpers.cacheKeys()], [`${ROOT}|1999|county|110000`]);
});

test('Atlas batch rejects response missing rootVersion and does not cache/tag it', async () => {
  const server = { root: ROOT };
  const app = await bootAtlasBatchHarness(server, {
    fetchHook: async ({ rec, result }) => {
      if (rec.province === '120000') {
        const broken = { ...result };
        delete broken.rootVersion;
        return broken;
      }
      return result;
    },
  });
  const batch = await app.api.fetchNativeProvinceBatch(1999, 'county', ['110000', '120000'], undefined);
  assert.equal(batch.results.length, 1);
  assert.equal(batch.results[0].code, '110000');
  assert.equal(batch.failed.some((item) => item.code === '120000'), true);
  assert.equal(app.helpers.cacheKeys().some((key) => key.includes('|120000')), false);
});

test('Atlas stale_root_version from explicit pin refreshes verified meta root and retries once', async () => {
  const server = { root: ROOT };
  const app = await bootAtlasBatchHarness(server, {
    fetchHook: async ({ rec, result }) => {
      if (rec.level !== 'county') return result;
      if (rec.forwardedRoot !== ROOT2) {
        const stale = new Error('原始精度数据版本与当前根不一致');
        stale.code = 'stale_root_version';
        throw stale;
      }
      return nativeResult(rec.province, ROOT2);
    },
  });
  server.root = ROOT2;
  const batch = await app.api.fetchNativeProvinceBatch(1999, 'county', ['110000', '120000'], undefined);
  assert.equal(batch.failed.length, 0);
  assert.equal(batch.results.length, 2);
  assert.equal(batch.results.every((item) => item.result.rootVersion === ROOT2), true);
  assert.equal(app.helpers.cacheKeys().every((key) => key.startsWith(`${ROOT2}|`)), true);
  assert.equal(app.calls.some((call) => call.province === '110000' && call.forwardedRoot === ROOT2), true,
    'stale pin must be retried under verified new root');
});

test('Atlas full old-root cache-hit switch path refetches B without manual nativeContract mutation', async () => {
  const server = { root: ROOT };
  const app = await bootAtlasBatchHarness(server);
  const seeded = await app.api.fetchNativeProvinceBatch(1999, 'county', ['110000', '120000'], undefined);
  assert.equal(seeded.results.length, 2);
  assert.equal(app.calls.length, 2);
  assert.deepEqual([...app.helpers.cacheKeys()].sort(), [`${ROOT}|1999|county|110000`, `${ROOT}|1999|county|120000`]);

  server.root = ROOT2;
  const switched = await app.api.fetchNativeProvinceBatch(1999, 'county', ['110000', '120000', '130000'], undefined);
  assert.equal(switched.results.length, 3);
  assert.equal(switched.results.every((item) => item.result.rootVersion === ROOT2), true);
  assert.equal(switched.results.every((item) => item.result.features[0].name === '合成县-B'), true);
  assert.doesNotThrow(() => app.api.mergeNativeBatch(switched.results));
  assert.equal(app.helpers.cacheKeys().every((key) => key.startsWith(`${ROOT2}|`)), true,
    'old-root cache entries must all be cleared once verified root changes');

  const before = app.calls.length;
  const refreshed = await app.api.fetchNativeProvinceBatch(1999, 'county', ['110000', '120000'], undefined);
  assert.equal(refreshed.results.length, 2);
  assert.equal(refreshed.results.every((item) => item.result.rootVersion === ROOT2), true);
  assert.equal(refreshed.results.every((item) => item.result.features[0].name === '合成县-B'), true);
  assert.equal(app.calls.length, before, 'new-root cache entries for already fetched codes should be reused');
});

test('geo.buildScene geometry cache honors rootVersion for same-reference rewrite and keeps native precision', () => {
  const geometry = {
    type: 'Polygon',
    coordinates: [[[115, 39], [117, 39], [117, 41], [115, 41], [115, 39]]],
  };
  const feature = { featureId: 'f1', level: 'province', name: '合成省', geometry };

  const sceneA = buildScene([feature], { precision: 'native', geometryVersion: ROOT });
  const pathA = sceneA.items[0].d;
  const bboxA = sceneA.items[0].bbox.join(',');
  const freshA = buildScene([feature], { precision: 'native', cache: false });
  assert.equal(pathA, freshA.items[0].d);
  assert.equal(sceneA.items[0].pointCount, freshA.items[0].pointCount, 'native precision must not be simplified');

  // Same geometry reference rewritten in place across a rootVersion change.
  geometry.coordinates = [[[115, 39], [121, 39], [121, 41], [115, 41], [115, 39]]];
  const sceneB = buildScene([feature], { precision: 'native', geometryVersion: ROOT2 });
  const freshB = buildScene([feature], { precision: 'native', cache: false });
  assert.notEqual(sceneB.items[0].d, pathA);
  assert.equal(sceneB.items[0].d, freshB.items[0].d);
  assert.notEqual(sceneB.items[0].bbox.join(','), bboxA);
});

test('Atlas wires rootVersion into buildScene; Home keys cache by root; MapCanvas stays props-driven', () => {
  const atlas = fs.readFileSync(path.join(HERE, '..', 'src', 'views', 'Atlas.vue'), 'utf8');
  const home = fs.readFileSync(path.join(HERE, '..', 'src', 'views', 'Home.vue'), 'utf8');
  const canvas = fs.readFileSync(path.join(HERE, '..', 'src', 'atlas', 'MapCanvas.vue'), 'utf8');
  const geo = fs.readFileSync(path.join(HERE, '..', 'src', 'atlas', 'geo.js'), 'utf8');

  assert.match(atlas, /geometryVersion:\s*typeof nativeContract\.value\?\.rootVersion === 'string'/);
  assert.match(atlas, /syncNativeProvinceCacheRoot/);
  assert.match(home, /function syncFeatureCacheRoot/);
  assert.match(home, /featureCacheKey\(value/);
  assert.match(home, /syncFeatureCacheRoot\(/);
  assert.match(geo, /geometryVersion/);
  assert.equal(/details\s*=\s*new Map|featureCache|itemCache|geometryCache/.test(canvas), false);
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

test('.rev:N immutable full-scope cache keeps rootVersion keys isolated', async () => {
  const store = new FakeCacheStore();
  globalThis.caches = { open: async () => store };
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
      headers: { 'Content-Type': 'application/json', 'X-CTAmap-Root-Version': root, 'X-CTAmap-Immutable-Revision': revOf(root) },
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
  assert.notEqual(createHash('sha256').update(bodyOf(ROOT)).digest('hex'), createHash('sha256').update(bodyOf(ROOT2)).digest('hex'));
});


function r3Meta(root) {
  return {
    ok: true, rootVersion: root, scope: 'native-test',
    fullCoverage: false, partial: true, previewOnly: false,
    coverage: {
      mode: 'phase', years: [1999], levels: ['province', 'prefecture', 'county'],
      provinces: ['110000', '120000'], complete: false, fullCoverage: false, notNationwide: true,
    },
    overlay: null,
  };
}

function r3CountyPayload(province, root) {
  const props = {
    featureId: `county-${province}`, code: String(province),
    name: `合成县-${root === ROOT2 ? 'B' : 'A'}`,
    level: 'county', provinceCode: String(province), provinceName: '合成省', year: 1999, kind: '县',
  };
  return {
    type: 'FeatureCollection', precision: 'native', year: 1999, level: 'county', province: String(province),
    rootVersion: root, scope: 'native-test', fullCoverage: false, partial: true, previewOnly: false,
    coverage: r3Meta(root).coverage, overlay: null, catalogueOnlyIds: [], warnings: [], reviewedOverlay: null,
    features: [{
      type: 'Feature', ...props, properties: props,
      geometry: { type: 'Polygon', coordinates: [[[115, 39], [root === ROOT2 ? 119 : 117, 39], [root === ROOT2 ? 119 : 117, 41], [115, 41], [115, 39]]] },
    }],
  };
}

test('r3 api.js: post-TTL old-root cache hit is rejected, TTL-within stays cached, and concurrent old response cannot backfill', async () => {
  const realFetch = globalThis.fetch;
  const realNow = Date.now;
  let fakeNow = 1_000_000;
  const server = { root: ROOT, featureCalls: 0, gate: null };
  globalThis.fetch = async (url) => {
    const u = new URL(String(url), 'http://localhost');
    if (u.pathname === '/api/native-features-meta') {
      return new Response(JSON.stringify(r3Meta(server.root)), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      });
    }
    if (u.pathname === '/api/native-features') {
      server.featureCalls += 1;
      const province = String(u.searchParams.get('province'));
      if (server.gate) {
        const gate = server.gate;
        await gate.promise;
        return new Response(JSON.stringify(r3CountyPayload(province, ROOT)), {
          status: 200, headers: { 'Content-Type': 'application/json', 'X-CTAmap-Root-Version': ROOT },
        });
      }
      const payload = r3CountyPayload(province, server.root);
      return new Response(JSON.stringify(payload), {
        status: 200, headers: { 'Content-Type': 'application/json', 'X-CTAmap-Root-Version': server.root },
      });
    }
    throw new Error(`unexpected fetch ${u.pathname}`);
  };
  try {
    Date.now = () => fakeNow;
    const api = await import(`../src/atlas/api.js?r3ttl=${Math.random()}`);
    await api.prepareNativeFeatures();
    const params = { year: 1999, level: 'county', province: '110000', rootVersion: ROOT };
    const first = await api.fetchNativeFeatures(params);
    assert.equal(first.rootVersion, ROOT);
    assert.equal(server.featureCalls, 1);
    fakeNow += 1000;
    const within = await api.fetchNativeFeatures(params);
    assert.equal(within.rootVersion, ROOT);
    assert.equal(server.featureCalls, 1, 'within 2s TTL cached behavior must stay unchanged');

    server.root = ROOT2;
    fakeNow += 1500;
    await assert.rejects(
      () => api.fetchNativeFeatures(params),
      (error) => error && error.code === 'stale_root_version',
    );
    assert.equal(server.featureCalls, 1, 'post-TTL stale pinned root must reject before old API cache/network');
    const freshB = await api.fetchNativeFeatures({ ...params, rootVersion: ROOT2 });
    assert.equal(freshB.rootVersion, ROOT2);
    assert.equal(server.featureCalls, 2, 'new root must miss old root feature cache');

    // Concurrent old-root response arrives after meta root moved to B: must not backfill old cache.
    const gate = deferred();
    const api2 = await import(`../src/atlas/api.js?r3backfill=${Math.random()}`);
    server.root = ROOT;
    server.featureCalls = 0;
    server.gate = gate;
    await api2.prepareNativeFeatures();
    const oldParams = { year: 1999, level: 'county', province: '110001', rootVersion: ROOT };
    const pending = api2.fetchNativeFeatures(oldParams);
    await waitFor(() => server.featureCalls === 1, 'old-root feature fetch started');
    server.root = ROOT2;
    fakeNow += 2500;
    await api2.prepareNativeFeatures();
    server.gate = null;
    gate.resolve();
    await assert.rejects(
      () => pending,
      (error) => error && error.code === 'stale_root_version',
    );
    const before = server.featureCalls;
    await assert.rejects(
      () => api2.fetchNativeFeatures(oldParams),
      (error) => error && error.code === 'stale_root_version',
    );
    assert.equal(server.featureCalls, before, 'stale explicit old root must reject before network and leave no old cache residue');
  } finally {
    Date.now = realNow;
    globalThis.fetch = realFetch;
  }
});

function createR3HomeHarness(options = {}) {
  const source = fs.readFileSync(new URL('../src/views/Home.vue', import.meta.url), 'utf8');
  const scriptMatch = source.match(/<script setup>([\s\S]*?)<\/script>/);
  assert.ok(scriptMatch, 'Home.vue missing script setup');
  const script = scriptMatch[1].replace(/^import[\s\S]*?from\s+['"][^'"]+['"];?[ \t]*$/gm, '');
  const ref = (value) => ({ value });
  const computed = (fn) => ({ get value() { return fn(); } });
  const lifecycle = { mounted: [], unmounted: [] };
  const host = {
    ref, computed, maritimePaths, maritimeSegments, resolveUnitSummaryView, watch: () => {},
    onMounted: (fn) => lifecycle.mounted.push(fn),
    onBeforeUnmount: (fn) => lifecycle.unmounted.push(fn),
    AbortController, setTimeout, clearTimeout, console, URL, URLSearchParams,
    fetchNativeLevelCounts: async (value) => makeCounts(Number(value), options.countsRoot ?? ROOT),
    fetch: async (url, init) => {
      const u = new URL(url, 'http://localhost');
      if (u.pathname === '/api/files') {
        return { ok: true, headers: { get: () => '' }, async json() { return { precision: 'native', files: [], scope: { availableYears: [1999] } }; } };
      }
      if (u.pathname === '/api/features') {
        if (init?.signal?.aborted) { const e = new Error('aborted'); e.name = 'AbortError'; throw e; }
        const year = Number(u.searchParams.get('year'));
        const bodyRoot = options.bodyRoot === undefined ? ROOT : options.bodyRoot;
        const headerRoot = options.headerRoot === undefined ? ROOT : options.headerRoot;
        const shapeRoot = bodyRoot || ROOT;
        const payload = { type: 'FeatureCollection', features: [homeFeature(year, shapeRoot)] };
        if (bodyRoot) payload.rootVersion = bodyRoot;
        return {
          ok: true,
          headers: { get: (name) => (String(name).toLowerCase() === 'x-ctamap-root-version' ? headerRoot : '') },
          async json() { return payload; },
        };
      }
      throw new Error(`unexpected fetch ${u.pathname}`);
    },
  };
  const ctx = vm.createContext(host);
  const expose = `\n;globalThis.__homeR3 = {
    loadYear,
    state: { year, features, loading, error, stats },
    helpers: {
      activeRootVersion: () => (typeof activeRootVersion === 'string' ? activeRootVersion : ''),
      cacheKeys: () => [...cache.keys()],
      cacheSize: () => cache.size,
    },
  };`;
  vm.runInContext(script + expose, ctx, { filename: 'Home.vue#r3' });
  return { api: ctx.__homeR3, state: ctx.__homeR3.state, helpers: ctx.__homeR3.helpers };
}

test('r3 Home: empty/whitespace headers do not false-conflict, missing root stays unbound, header/body conflict fails closed', async () => {
  for (const [label, bodyRoot, headerRoot] of [
    ['empty header', ROOT, ''],
    ['whitespace header', ROOT, '   '],
    ['matching header', ROOT, ROOT],
  ]) {
    const home = createR3HomeHarness({ bodyRoot, headerRoot, countsRoot: ROOT });
    await home.api.loadYear(1999);
    await waitFor(() => !home.state.loading.value, `Home ${label} settled`);
    assert.equal(home.state.features.value.length, 1, `${label} should accept valid body root`);
    assert.equal(home.helpers.activeRootVersion(), ROOT, `${label} must bind trimmed body root`);
    assert.equal(home.helpers.cacheSize(), 1, `${label} may cache verified geometry`);
    assert.equal(home.state.error.value, '');
  }

  const noRoot = createR3HomeHarness({ bodyRoot: '', headerRoot: '   ', countsRoot: ROOT });
  await noRoot.api.loadYear(1999);
  await waitFor(() => !noRoot.state.loading.value, 'Home missing root settled');
  assert.equal(noRoot.helpers.activeRootVersion(), '', 'missing body/whitespace header must not bind old root');
  assert.equal(noRoot.helpers.cacheSize(), 0, 'missing root geometry must not be cached');

  const conflict = createR3HomeHarness({ bodyRoot: ROOT, headerRoot: ROOT2, countsRoot: ROOT });
  await conflict.api.loadYear(1999);
  await waitFor(() => !conflict.state.loading.value, 'Home conflict settled');
  assert.equal(conflict.state.features.value.length, 0, 'header/body conflict must not display geometry');
  assert.equal(conflict.helpers.activeRootVersion(), '', 'header/body conflict must not bind root');
  assert.equal(conflict.helpers.cacheSize(), 0, 'header/body conflict must not cache geometry');
  assert.ok(conflict.state.error.value, 'header/body conflict must surface error');
});

test('r4 api.js: cached meta B within TTL rejects explicit old root A without accepting or backfilling old A', async () => {
  const realFetch = globalThis.fetch;
  const realNow = Date.now;
  let fakeNow = 1_000_000;
  let metaCalls = 0;
  let featureCalls = 0;
  const server = { root: ROOT2 };
  let servedFeatureRoot = ROOT; // stale old-root payload until switched below
  globalThis.fetch = async (url) => {
    const u = new URL(String(url), 'http://localhost');
    if (u.pathname === '/api/native-features-meta') {
      metaCalls += 1;
      return new Response(JSON.stringify(r3Meta(server.root)), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      });
    }
    if (u.pathname === '/api/native-features') {
      featureCalls += 1;
      const province = String(u.searchParams.get('province'));
      const payload = r3CountyPayload(province, servedFeatureRoot);
      return new Response(JSON.stringify(payload), {
        status: 200, headers: { 'Content-Type': 'application/json', 'X-CTAmap-Root-Version': servedFeatureRoot },
      });
    }
    throw new Error(`unexpected fetch ${u.pathname}`);
  };
  try {
    Date.now = () => fakeNow;
    const api = await import(`../src/atlas/api.js?r4metaB=${Math.random()}`);
    const prepared = await api.prepareNativeFeatures();
    assert.equal(prepared.rootVersion, ROOT2);
    const params = { year: 1999, level: 'county', province: '110000', rootVersion: ROOT };
    await assert.rejects(
      () => api.fetchNativeFeatures(params),
      (error) => error && error.code === 'stale_root_version',
    );
    await assert.rejects(
      () => api.fetchNativeFeatures(params),
      (error) => error && error.code === 'stale_root_version',
    );
    assert.equal(featureCalls, 0, 'no old-root feature response may be accepted or cached while meta B is current');
    // Explicit current root B remains usable after blocked old A.
    servedFeatureRoot = ROOT2;
    const okB = await api.fetchNativeFeatures({ ...params, rootVersion: ROOT2 });
    assert.equal(okB.rootVersion, ROOT2);
  } finally {
    Date.now = realNow;
    globalThis.fetch = realFetch;
  }
});

test('r4 Home: stats(B) before late feature(A) discards stale old A (no commit/bind/cache)', async () => {
  const server = { root: ROOT };
  const countsGate = deferred();
  const featureGate = deferred();
  const home = createHome(server, {
    countsRoot: ROOT2,
    featureRoot: ROOT,
    countsHook: async ({ result }) => {
      await countsGate.promise;
      return result;
    },
    featuresHook: async () => {
      await featureGate.promise;
    },
  });
  home.state.year.value = 1999;
  const loading = home.api.loadYear(1999);
  await waitFor(() => home.state.statsLoading.value, 'counts request started');
  countsGate.resolve();
  await waitFor(() => home.state.stats.value?.rootVersion === ROOT2, 'stats B committed');
  featureGate.resolve();
  await loading;
  await waitFor(() => !home.state.loading.value, 'Home load settled');
  assert.equal(home.state.features.value.length, 0, 'late old-root feature A must not be committed');
  assert.notEqual(home.api.helpers.activeRootVersion(), ROOT, 'activeRoot must not bind old root A');
  assert.equal(home.api.helpers.cacheKeys().some((key) => key.startsWith(`${ROOT}|`)), false, 'no old-root A cache entry');
  assert.ok(home.state.error.value, 'root mismatch must fail closed with an error');
});
