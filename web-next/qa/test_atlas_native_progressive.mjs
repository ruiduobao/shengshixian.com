/*
 * Native progressive stream + Atlas catalogue-toggle/cache regressions.
 * Synthetic fixtures only; relative imports; no network/browser/D samples.
 * Run: node --test qa/test_atlas_native_progressive.mjs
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
import { requestNativeImmutable } from '../src/atlas/immutable-fullscope-cache.js';
import * as atlasApi from '../src/atlas/api.js';
import { drillLevelLabel, drillReturnTarget, nextDrillLevel, normalizeDrillLevel, resolveDrillFeatures } from '../src/atlas/drilldown.js';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const encoder = new TextEncoder();
const sha = (s) => createHash('sha256').update(s).digest('hex');
const ROOT = 'a'.repeat(64);
const ROOT2 = 'b'.repeat(64);
const revOf = (root) => `${root}.${'c'.repeat(64)}`;
const URL_ALL = 'https://www.shengshixian.com/api/native-features?year=1999&level=province&province=all';

class FakeCacheStore {
  constructor() { this.map = new Map(); }
  async match(request) { const url = typeof request === 'string' ? request : request.url; const e = this.map.get(url); if (!e) return undefined; return new Response(e.body.slice(), { status: 200, headers: e.headers }); }
  async put(request, response) { const url = typeof request === 'string' ? request : request.url; const body = new Uint8Array(await response.arrayBuffer()); this.map.set(url, { body, headers: new Headers(response.headers) }); }
  async delete(request) { const url = typeof request === 'string' ? request : request.url; return this.map.delete(url); }
  async keys() { return [...this.map.keys()].map((url) => new Request(url, { method: 'GET' })); }
}
let cacheStore = new FakeCacheStore();
function resetCaches() { cacheStore = new FakeCacheStore(); globalThis.caches = { open: async () => cacheStore }; }
resetCaches();

function makeFeature(index, year = 1999) {
  const codes = ['110000', '120000', '130000'];
  const code = codes[index];
  return {
    type: 'Feature',
    properties: {
      featureId: `prov-${code}`,
      code,
      name: `合成省-${code}`,
      level: 'province',
      provinceCode: code,
      provinceName: `合成省-${code}`,
      year,
      kind: '省',
    },
    geometry: { type: 'Polygon', coordinates: [[[115, 39], [117, 39], [117, 41], [115, 41], [115, 39]]] },
  };
}
function makeMeta({ rootVersion = ROOT, year = 1999, catalogueOnlyIds = [] } = {}) {
  return {
    type: 'FeatureCollection', precision: 'native', catalogueOnlyIds, rootVersion,
    scope: 'native-1999-preview', fullCoverage: false, partial: true, previewOnly: false,
    nationwideForYear: false,
    coverage: {
      mode: 'native-1999-preview', complete: false, fullCoverage: false, notNationwide: true,
      years: [year], levels: ['province', 'prefecture', 'county'],
      provinces: ['110000', '120000', '130000'],
      scopeIds: [`${year}/province/all`], completeScopeIds: [`${year}/province/all`],
    },
    overlay: null, baselineDependency: null,
    rootIndexSha256: 'c'.repeat(64), manifestSha256: 'd'.repeat(64), fullScopeRegistrySha256: null,
  };
}
function streamedBody({ features, meta = makeMeta(), oldFormat = false, tailCatalogueOnlyIds = [] } = {}) {
  const hasPrefixCatalogue = Object.prototype.hasOwnProperty.call(meta, 'catalogueOnlyIds');
  if (oldFormat) {
    return JSON.stringify({
      ...meta, features,
      catalogueOnlyIds: hasPrefixCatalogue ? meta.catalogueOnlyIds : tailCatalogueOnlyIds,
    });
  }
  const metaText = JSON.stringify(meta).slice(0, -1);
  let text = `${metaText},"features":[\n`;
  features.forEach((feature, index) => {
    text += JSON.stringify(feature);
    if (index < features.length - 1) text += ',';
    text += '\n';
  });
  const tail = hasPrefixCatalogue ? '' : `,"catalogueOnlyIds":${JSON.stringify(tailCatalogueOnlyIds)}`;
  return `${text}]${tail}}`;
}
function streamResponse(bodyText, { headers = {}, errorAfterPiece = null, pieceSize = 500 } = {}) {
  const bytes = encoder.encode(bodyText);
  const pieces = [];
  for (let i = 0; i < bytes.length; i += pieceSize) pieces.push(bytes.slice(i, i + pieceSize));
  let index = 0;
  const stream = new ReadableStream({
    async pull(controller) {
      if (errorAfterPiece !== null && index === errorAfterPiece) {
        await new Promise((r) => setTimeout(r, 1));
        controller.error(new TypeError('network reset'));
        return;
      }
      if (index >= pieces.length) { controller.close(); return; }
      controller.enqueue(pieces[index++]);
    },
  });
  return new Response(stream, {
    status: 200,
    headers: { 'Content-Type': 'application/json; charset=utf-8', ...headers },
  });
}

test('immutable stream: partials wait for cache commit, full cache SHA, warm 304', async () => {
  resetCaches();
  const features = [makeFeature(0), makeFeature(1), makeFeature(2)];
  const meta = makeMeta({ catalogueOnlyIds: ['prov-120000'] });
  const body = streamedBody({ features, meta });
  const partials = [];
  let sawCacheDuringPartial = false;
  const data = await requestNativeImmutable({
    url: URL_ALL,
    params: { year: 1999, level: 'province', province: 'all', rootVersion: ROOT, anonymous: true },
    fetchImpl: async () => streamResponse(body, { headers: { 'X-CTAmap-Root-Version': ROOT, 'X-CTAmap-Immutable-Revision': revOf(ROOT) } }),
    onPartial: (partial) => {
      if (cacheStore.map.size) sawCacheDuringPartial = true;
      partials.push({ count: partial.features.length, cat: partial.catalogueOnlyIds });
    },
  });
  assert.equal(sawCacheDuringPartial, false);
  assert.deepEqual(partials.map((p) => p.count), [1, 2, 3]);
  for (const p of partials) assert.deepEqual(p.cat, ['prov-120000']);
  assert.equal(data.features.length, 3);
  assert.equal(cacheStore.map.size, 1);
  const stored = [...cacheStore.map.values()][0];
  const storedText = new TextDecoder().decode(stored.body);
  assert.equal(storedText, body);
  assert.equal(sha(storedText), sha(body));

  const partialWarm = [];
  const warm = await requestNativeImmutable({
    url: URL_ALL,
    params: { year: 1999, level: 'province', province: 'all', rootVersion: ROOT, anonymous: true },
    fetchImpl: async (_url, init) => {
      assert.equal(init.headers['If-None-Match'], `"${revOf(ROOT)}"`);
      return new Response(null, { status: 304, headers: { ETag: `"${revOf(ROOT)}"`, 'X-CTAmap-Immutable-Revision': revOf(ROOT) } });
    },
    onPartial: (p) => partialWarm.push(p.features.length),
  });
  assert.equal(warm.features.length, 3);
  assert.deepEqual(partialWarm, []);
  assert.equal(cacheStore.map.size, 1);
});

test('immutable stream: untrusted prefix suppresses partial; Compare no-onProgress old path exact + cache SHA', async () => {
  resetCaches();
  const features = [makeFeature(0, 2000), makeFeature(1, 2000)];
  const { catalogueOnlyIds: _drop, ...metaNoCat } = makeMeta({ rootVersion: ROOT2, year: 2000 });
  const body = streamedBody({ features, meta: metaNoCat, tailCatalogueOnlyIds: ['prov-120000'] });
  const partials = [];
  const data = await requestNativeImmutable({
    url: URL_ALL,
    params: { year: 2000, level: 'province', province: 'all', rootVersion: ROOT2, anonymous: true },
    fetchImpl: async () => streamResponse(body, { headers: { 'X-CTAmap-Root-Version': ROOT2, 'X-CTAmap-Immutable-Revision': revOf(ROOT2) } }),
    onPartial: (p) => partials.push(p.features.length),
  });
  assert.deepEqual(partials, []);
  assert.deepEqual(data.catalogueOnlyIds, ['prov-120000']);
  assert.equal(cacheStore.map.size, 1);
  const stored = new TextDecoder().decode([...cacheStore.map.values()][0].body);
  assert.equal(sha(stored), sha(body));

  // Compare-style call through api.js without onProgress uses old full-response path.
  resetCaches();
  const previousFetch = globalThis.fetch;
  const compareFeatures = [makeFeature(0, 2001), makeFeature(1, 2001)];
  const compareBody = streamedBody({ features: compareFeatures, meta: makeMeta({ rootVersion: ROOT2, year: 2001 }) });
  globalThis.fetch = async () => new Response(compareBody, {
    status: 200,
    headers: { 'X-CTAmap-Root-Version': ROOT2, 'X-CTAmap-Immutable-Revision': revOf(ROOT2) },
  });
  try {
    const result = await atlasApi.fetchNativeFeatures({
      year: 2001, level: 'province', province: 'all', rootVersion: ROOT2,
    }, undefined);
    assert.equal(result.features.length, 2);
    assert.equal(result.features[0].year, 2001);
    assert.equal(cacheStore.map.size, 1);
    const cachedCompare = new TextDecoder().decode([...cacheStore.map.values()][0].body);
    assert.equal(sha(cachedCompare), sha(compareBody));
  } finally { globalThis.fetch = previousFetch; }
});

test('api recovery: network interruption after partial rejects, zero cache, retry recovers', async () => {
  resetCaches();
  const previousFetch = globalThis.fetch;
  const features = [makeFeature(0, 2002), makeFeature(1, 2002), makeFeature(2, 2002)];
  const body = streamedBody({ features, meta: makeMeta({ year: 2002 }) });
  const lines = body.split('\n');
  const firstPart = encoder.encode(`${lines[0]}\n${lines[1]}\n`);
  let mode = 'broken';
  globalThis.fetch = async () => {
    if (mode === 'ok') {
      return streamResponse(body, { headers: { 'X-CTAmap-Root-Version': ROOT, 'X-CTAmap-Immutable-Revision': revOf(ROOT) } });
    }
    let step = 0;
    const stream = new ReadableStream({
      async pull(controller) {
        step += 1;
        if (step === 1) { controller.enqueue(firstPart); return; }
        await new Promise((r) => setTimeout(r, 1));
        controller.error(new TypeError('network reset'));
      },
    });
    return new Response(stream, { status: 200, headers: { 'X-CTAmap-Root-Version': ROOT, 'X-CTAmap-Immutable-Revision': revOf(ROOT) } });
  };
  try {
    const progress = [];
    let rejected = null;
    try {
      await atlasApi.fetchNativeFeatures({
        year: 2002, level: 'province', province: 'all', rootVersion: ROOT,
        onProgress: (p) => progress.push(p.features.length),
      }, undefined);
    } catch (error) { rejected = error; }
    assert.ok(rejected);
    assert.deepEqual(progress, [1]);
    assert.equal(cacheStore.map.size, 0);
    mode = 'ok';
    const progress2 = [];
    const recovered = await atlasApi.fetchNativeFeatures({
      year: 2002, level: 'province', province: 'all', rootVersion: ROOT,
      onProgress: (p) => progress2.push(p.features.length),
    }, undefined);
    assert.equal(recovered.features.length, 3);
    assert.deepEqual(progress2, [1, 2, 3]);
    assert.equal(cacheStore.map.size, 1);
    const stored = new TextDecoder().decode([...cacheStore.map.values()][0].body);
    assert.equal(sha(stored), sha(body));
  } finally { globalThis.fetch = previousFetch; }
});

// ---- Compact Atlas state harness (same mechanism as verified harness; synthetic only) ----
const META = {
  ok: true, rootVersion: ROOT, scope: 'native-1999-preview',
  fullCoverage: false, partial: true, previewOnly: false,
  coverage: {
    mode: 'phase', years: [1999, 2000], levels: ['province', 'prefecture', 'county'],
    provinces: ['110000', '120000', '130000'],
    scopeIds: ['1999/province/all', '1999/province/110000', '2000/province/all', '2000/province/110000'],
    completeScopeIds: ['1999/province/all', '2000/province/all'],
  },
  overlay: null,
};
const PROVINCES = [
  ['110000', '合成省-110000'], ['120000', '合成省-120000'], ['130000', '合成省-130000'],
];
function provinceFeature(index, year = 1999) {
  const [code, name] = PROVINCES[index];
  const props = {
    featureId: `prov-${code}`, code, name, level: 'province', provinceCode: code,
    provinceName: name, year, kind: '省',
  };
  return { featureId: `prov-${code}`, code, name, level: 'province', provinceCode: code, provinceName: name, year, kind: '省', properties: props, geometry: null };
}
const ALL_FEATURES = PROVINCES.map((_, i) => provinceFeature(i));

// Official native year-index record totals (synthetic harness copy; no D samples).
const OFFICIAL_COUNTS = {
  1949: { province: 51, prefecture: 523, county: 2632, catalogueOnly: { province: 0, prefecture: 0, county: 384 }, scope000000: { province: 0, prefecture: 1, county: 1 } },
  1960: { province: 31, prefecture: 283, county: 2238, catalogueOnly: { province: 0, prefecture: 0, county: 205 }, scope000000: { province: 0, prefecture: 1, county: 1 } },
  1999: { province: 35, prefecture: 347, county: 2871, catalogueOnly: { province: 0, prefecture: 0, county: 0 }, scope000000: { province: 1, prefecture: 1, county: 1 } },
  2026: { province: 34, prefecture: 345, county: 2854, catalogueOnly: { province: 0, prefecture: 0, county: 0 }, scope000000: { province: 0, prefecture: 0, county: 1 } },
};
function makeCounts(year = 1999, { rootVersion = ROOT, province, prefecture, county, catalogueOnly, scope000000 } = {}) {
  const base = OFFICIAL_COUNTS[Number(year)] || OFFICIAL_COUNTS[1999];
  const p = province ?? base.province;
  const pr = prefecture ?? base.prefecture;
  const c = county ?? base.county;
  const cat = { ...(catalogueOnly || base.catalogueOnly) };
  const car = { ...(scope000000 || base.scope000000) };
  return {
    ok: true, year: Number(year), rootVersion,
    province: p, prefecture: pr, county: c, total: p + pr + c,
    catalogueOnly: { ...cat, total: (cat.province || 0) + (cat.prefecture || 0) + (cat.county || 0) },
    scope000000: { ...car, total: (car.province || 0) + (car.prefecture || 0) + (car.county || 0) },
  };
}

function makeCountsPayload(year = 1999, opts = {}) {
  const c = makeCounts(year, opts);
  return {
    ok: true,
    year: c.year,
    rootVersion: c.rootVersion,
    levelCounts: { year: c.year, province: c.province, prefecture: c.prefecture, county: c.county, total: c.total },
    catalogueOnly: c.catalogueOnly,
    scope000000: c.scope000000,
  };
}
function createAtlas(initialUrl, { allowYear2000 = false, countsHook: initialCountsHook = null, yearsHook = null, catalogHook = null, metaHook = null, relationHook: initialRelationHook = null, combinedMetaHook = null, reviewHook = null } = {}) {
  const source = fs.readFileSync(new URL('../src/views/Atlas.vue', import.meta.url), 'utf8');
  const scriptMatch = source.match(/<script setup>([\s\S]*?)<\/script>/);
  if (!scriptMatch) throw new Error('Atlas.vue missing script setup');
  const script = scriptMatch[1].replace(/^import[\s\S]*?from\s+['"][^'"]+['"];?[ \t]*$/gm, '');
  const u = new URL(initialUrl, 'http://localhost');
  const loc = { pathname: u.pathname, search: u.search };
  const location = {
    get pathname() { return loc.pathname; }, get search() { return loc.search; },
    get origin() { return 'http://localhost'; }, get href() { return `http://localhost${loc.pathname}${loc.search}`; },
  };
  let historyState = null;
  const historyCalls = [];
  const events = [];
  const windowMock = {
    location,
    history: { get state() { return historyState; }, replaceState(s, _t, url) { historyState = s; historyCalls.push({ url: String(url) }); const n = new URL(url, 'http://localhost'); loc.pathname = n.pathname; loc.search = n.search; } },
    addEventListener() {}, removeEventListener() {}, dispatchEvent(event) { events.push(event?.type || String(event)); return true; }, setTimeout, clearTimeout,
  };
  const calls = [];
  let fetchHook = null;
  const relationCalls = [];
  const relationClearCalls = [];
  let relationHook = initialRelationHook;
  const countsCalls = [];
  const reviewCalls = [];
  let countsHook = initialCountsHook;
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
    FALLBACK_YEARS: [1999, 2000],
    fetchCatalog: async (requestedYear) => {
      if (typeof catalogHook === 'function') return await catalogHook(requestedYear);
      return {
        year: Number(requestedYear) || 1999, sourceYear: Number(requestedYear) || 1999, inherited: false,
        levels: { province: PROVINCES.map(([code, name]) => ({ code, name, count: 1, bbox: [73, 18, 135, 54] })) },
      };
    },
    fetchReviews: async (requestedYear) => {
      reviewCalls.push(Number(requestedYear));
      if (typeof reviewHook === 'function') return await reviewHook(Number(requestedYear));
      return [];
    },
    fetchYears: async () => (typeof yearsHook === 'function' ? await yearsHook() : [1999, 2000]),
    fetchNativeLevelCounts: async (requestedYear, signal) => {
      const numericYear = Number(requestedYear);
      countsCalls.push({ year: numericYear });
      if (signal?.aborted) {
        const error = new Error('aborted');
        error.name = 'AbortError';
        throw error;
      }
      if (typeof countsHook === 'function') return await countsHook(numericYear, signal);
      return makeCounts(numericYear);
    },
    prepareNativeFeatures: async () => (typeof metaHook === 'function' ? await metaHook() : JSON.parse(JSON.stringify(META))),
    ...(typeof combinedMetaHook === 'function'
      ? {
          prepareNativeMetaAndCounts: async (requestedYear, signal) => await combinedMetaHook(Number(requestedYear), signal),
        }
      : {}),
    isAbortError: (error) => Boolean(error && (error.aborted || error.name === 'AbortError')),
    nativeAvailableYears: (meta) => (meta && meta.coverage && Array.isArray(meta.coverage.years) ? meta.coverage.years : [1999, 2000]),
    nativeAllowsCompleteScopeAll: (meta, year, level, province = 'all') => {
      if (!meta || meta.fullCoverage === true) return true;
      if (meta.partial !== true || String(province) !== 'all' || String(level) !== 'province') return false;
      const complete = Array.isArray(meta.coverage?.completeScopeIds) ? meta.coverage.completeScopeIds : [];
      return Number.isInteger(Number(year)) && complete.includes(`${Number(year)}/${level}/all`);
    },
    qualityNotices: () => [],
    drillLevelLabel, drillReturnTarget, nextDrillLevel, normalizeDrillLevel, resolveDrillFeatures,
    createParentRelationLoader: () => ({
      async load(year, province, opts = {}) {
        relationCalls.push({ year: Number(year), province: String(province), rootVersion: opts.rootVersion || '' });
        if (opts.signal?.aborted) { const error = new Error('aborted'); error.name = 'AbortError'; throw error; }
        if (typeof relationHook === 'function') return await relationHook({ year: Number(year), province: String(province), rootVersion: opts.rootVersion || '', signal: opts.signal });
        return null;
      },
      clearCache() { relationClearCalls.push(true); },
    }),
    buildScene: () => ({ bbox: null }),
    project: (lon, lat) => [Number(lon) * 100, Number(lat) * 100],
    geometryGate: () => false, isGeometryProposal: () => false, looksLikeGeometry: () => false, proposalFeatureId: () => '',
    fetchNativeFeatures: async (params = {}) => {
      const { year, level, province, featureId, onProgress } = params;
      const record = { year: Number(year), level: String(level), province: String(province), featureId: featureId == null ? '' : String(featureId) };
      calls.push(record);
      if (!(record.year === 1999 || (allowYear2000 && record.year === 2000))) throw new Error(`unexpected year ${record.year}`);
      let features = level === 'province'
        ? (province === 'all' ? ALL_FEATURES.slice() : ALL_FEATURES.filter((f) => f.code === province || f.provinceCode === province))
        : [];
      if (record.year === 2000) features = features.map((f) => ({ ...f, year: 2000, properties: { ...f.properties, year: 2000 } }));
      if (record.featureId) features = features.filter((f) => f.featureId === record.featureId);
      const result = {
        year: record.year, level: record.level, province: record.province, features,
        precision: 'native', reviewedOverlay: null, catalogueOnlyIds: [], warnings: [],
        historicalReference: false, precisionNote: '', rejected: false, rootVersion: ROOT,
        scope: META.scope, fullCoverage: false, partial: true, previewOnly: false,
        coverage: JSON.parse(JSON.stringify(META.coverage)), overlay: null,
      };
      if (typeof fetchHook === 'function') {
        const hooked = fetchHook({ record, result, onProgress });
        if (hooked && typeof hooked.then === 'function') return await hooked;
      }
      return result;
    },
  };
  host.__lifecycle = lifecycle;
  const context = vm.createContext(host);
  const expose = `\n;globalThis.__atlas = {
    boot, loadFeatures, selectSearchResult, selectFeature, setLevel, setProvince, setYear, resetNativeState, retry,
    onMapDrill, backFromDrill,
    unmount: () => { for (const fn of __lifecycle.unmounted) fn() },
    state: { year, level, province, lastProvince, featureId, features, featuresKey, featuresLoading, precision,
      precisionMessage, nativeContract, nativeContractStateName, featuresError, catalogueOnlyIds, showCatalogueReference,
      nativeLevelCounts, nativeCountsLoading, nativeCountsError, yearsWarning, catalogError,
      drillParent, drillParentFeature, drillParentError, drillParentLoading, drillRelation, drillRelationLoading,
      drillResolution, visibleFeatures, selected, mapBBox, compareHref },
    helpers: {
      sceneFeatures: () => sceneFeatures.value,
      catalogueOnlyIds: () => [...catalogueOnlyIds.value],
      levelCount: (key) => levelCount(key),
      levelButtonTitle: (key) => levelButtonTitle(key),
      countSummary: (group) => countSummary(group),
      nativeCountsInfo: () => nativeCountsInfo.value,
    }
  };`;
  vm.runInContext(script + expose, context, { filename: 'Atlas.vue#script-setup' });
  return {
    api: context.__atlas, state: context.__atlas.state,
    calls, countsCalls, reviewCalls, historyCalls, events, relationCalls,
    relationClearCount: () => relationClearCalls.length,
    navigateTo(url) {
      const next = new URL(url, 'http://localhost');
      loc.pathname = next.pathname;
      loc.search = next.search;
    },
    setFetchHook(fn) { fetchHook = fn; },
    setCountsHook(fn) { countsHook = fn; },
    setRelationHook(fn) { relationHook = fn; },
    currentUrl() { return `http://localhost${loc.pathname}${loc.search}`; },
  };
}
async function settle(state) {
  for (let i = 0; i < 100; i += 1) {
    await new Promise((r) => setTimeout(r, 0));
    if (!state.featuresLoading.value) return;
  }
  throw new Error('Atlas simulation did not settle');
}

test('Atlas catalogue toggle: same-scope/root true survives partial/final; default hidden; scope/year/root/reset old semantics', async () => {
  // Positive: user explicitly turns on after first partial; survives second partial and final.
  const app = createAtlas('/atlas/?year=1999&level=province');
  const catId = 'prov-120000';
  let release;
  const gate = new Promise((r) => { release = r; });
  const captured = {};
  app.setFetchHook(async ({ record, result, onProgress }) => {
    if (record.province !== 'all') return result;
    await Promise.resolve();
    onProgress({ ...result, features: result.features.slice(0, 2), catalogueOnlyIds: [catId] });
    captured.first = {
      show: app.state.showCatalogueReference.value,
      shown: app.api.helpers.sceneFeatures().map((f) => f.featureId),
    };
    await gate;
    onProgress({ ...result, features: result.features.slice(0, 3), catalogueOnlyIds: [catId] });
    captured.second = {
      show: app.state.showCatalogueReference.value,
      shown: app.api.helpers.sceneFeatures().map((f) => f.featureId),
    };
    return { ...result, catalogueOnlyIds: [catId] };
  });
  const bootPromise = app.api.boot();
  const deadline = Date.now() + 1200;
  while (!captured.first && Date.now() < deadline) await new Promise((r) => setTimeout(r, 1));
  assert.equal(captured.first.show, false);
  assert.equal(captured.first.shown.includes(catId), false, 'default first batch hides catalogue-only');
  app.state.showCatalogueReference.value = true;
  assert.equal(app.api.helpers.sceneFeatures().some((f) => f.featureId === catId), true);
  release();
  await bootPromise;
  await settle(app.state);
  assert.equal(captured.second.show, true);
  assert.equal(captured.second.shown.includes(catId), true);
  assert.equal(app.state.showCatalogueReference.value, true);
  assert.equal(app.api.helpers.sceneFeatures().some((f) => f.featureId === catId), true);

  // Scope switch (province) clears old true.
  app.api.setProvince('110000');
  await settle(app.state);
  assert.equal(app.state.showCatalogueReference.value, false);
  assert.equal(app.state.featuresKey.value, '1999|province|110000');

  // Reset clears true.
  app.state.showCatalogueReference.value = true;
  app.api.resetNativeState();
  assert.equal(app.state.showCatalogueReference.value, false);

  // Root switch same scope: old-root true cleared on new-root partial/final.
  const rootApp = createAtlas('/atlas/?year=1999&level=province');
  let rootRelease;
  const rootGate = new Promise((r) => { rootRelease = r; });
  let rootCalls = 0;
  const rootCaptured = {};
  rootApp.setFetchHook(async ({ record, result, onProgress }) => {
    if (record.province !== 'all') return result;
    rootCalls += 1;
    if (rootCalls === 1) {
      await Promise.resolve();
      onProgress({ ...result, features: result.features.slice(0, 2), catalogueOnlyIds: [catId] });
      await rootGate;
      return { ...result, catalogueOnlyIds: [catId] };
    }
    await Promise.resolve();
    onProgress({ ...result, rootVersion: ROOT2, features: result.features.slice(0, 2), catalogueOnlyIds: [catId] });
    rootCaptured.partial = {
      show: rootApp.state.showCatalogueReference.value,
      shown: rootApp.api.helpers.sceneFeatures().map((f) => f.featureId),
    };
    return { ...result, rootVersion: ROOT2, catalogueOnlyIds: [catId] };
  });
  const rootBoot = rootApp.api.boot();
  const rootDeadline = Date.now() + 1200;
  while (rootApp.state.features.value.length < 2 && Date.now() < rootDeadline) await new Promise((r) => setTimeout(r, 1));
  rootApp.state.showCatalogueReference.value = true;
  rootRelease();
  await rootBoot;
  await settle(rootApp.state);
  assert.equal(rootApp.state.showCatalogueReference.value, true);
  await rootApp.api.loadFeatures({ force: true });
  await settle(rootApp.state);
  assert.equal(rootCaptured.partial.show, false, 'new root clears old-root toggle');
  assert.equal(rootApp.state.showCatalogueReference.value, false);
  assert.equal(rootApp.api.helpers.sceneFeatures().some((f) => f.featureId === catId), false);

  // Year switch clears old true and keeps hidden.
  const yearApp = createAtlas('/atlas/?year=1999&level=province', { allowYear2000: true });
  let yearRelease;
  const yearGate = new Promise((r) => { yearRelease = r; });
  const yearCaptured = {};
  yearApp.setFetchHook(async ({ record, result, onProgress }) => {
    if (record.level !== 'province' || record.province !== 'all') return result;
    await Promise.resolve();
    onProgress({ ...result, features: result.features.slice(0, 2), catalogueOnlyIds: [catId] });
    if (record.year === 1999) {
      yearCaptured.partial = {
        show: yearApp.state.showCatalogueReference.value,
        shown: yearApp.api.helpers.sceneFeatures().map((f) => f.featureId),
      };
      await yearGate;
    }
    return { ...result, catalogueOnlyIds: [catId] };
  });
  const yearBoot = yearApp.api.boot();
  const yearDeadline = Date.now() + 1200;
  while (!yearCaptured.partial && Date.now() < yearDeadline) await new Promise((r) => setTimeout(r, 1));
  assert.equal(yearCaptured.partial.show, false);
  assert.equal(yearCaptured.partial.shown.includes(catId), false);
  yearApp.state.showCatalogueReference.value = true;
  yearRelease();
  await yearBoot;
  await settle(yearApp.state);
  assert.equal(yearApp.state.showCatalogueReference.value, true);
  await yearApp.api.setYear(2000);
  const yearDeadline2 = Date.now() + 1500;
  while (!(yearApp.state.featuresKey.value === '2000|province|all' && !yearApp.state.featuresLoading.value) && Date.now() < yearDeadline2) {
    await new Promise((r) => setTimeout(r, 1));
  }
  await settle(yearApp.state);
  assert.equal(yearApp.state.showCatalogueReference.value, false);
  assert.equal(yearApp.api.helpers.sceneFeatures().some((f) => f.featureId === catId), false);
});


// ---- Native count-source regressions: API, Atlas buttons/policy, Home stats ----
async function waitFor(predicate, label = 'condition', timeoutMs = 1200) {
  const deadline = Date.now() + timeoutMs;
  while (!predicate()) {
    if (Date.now() > deadline) throw new Error(`Timed out waiting for ${label}`);
    await new Promise((resolve) => setTimeout(resolve, 1));
  }
}
async function settleCounts(state) {
  await waitFor(() => !state.nativeCountsLoading.value, 'native counts');
}

test('native level counts API: scoped meta cache, root/year isolation, stale root, abort, no geometry', async () => {
  const rootA = '1'.repeat(64);
  const rootB = '2'.repeat(64);
  const rootC = '3'.repeat(64);
  const rootD = '4'.repeat(64);
  const rootE = '5'.repeat(64);
  const previousFetch = globalThis.fetch;
  let mockRoot = rootA;
  const calls = [];
  globalThis.fetch = async (url, init = {}) => {
    const u = new URL(typeof url === 'string' ? url : url.url, 'http://localhost');
    calls.push({ path: u.pathname, query: u.search, method: init.method || 'GET' });
    if (u.pathname === '/api/native-features-meta' && !u.searchParams.get('level')) {
      const meta = {
        ...META,
        rootVersion: mockRoot,
        coverage: { ...META.coverage, complete: false, fullCoverage: false, notNationwide: true },
      };
      return new Response(JSON.stringify(meta), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      });
    }
    if (u.pathname === '/api/native-features-meta' && u.searchParams.get('level')) {
      const year = Number(u.searchParams.get('year'));
      return new Response(JSON.stringify(makeCountsPayload(year, { rootVersion: mockRoot })), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      });
    }
    throw new Error(`unexpected fetch ${u.pathname}${u.search}`);
  };
  try {
    atlasApi.setNativeRootVersion(rootA);
    mockRoot = rootA;
    calls.length = 0;
    const first = await atlasApi.fetchNativeLevelCounts(1999, undefined);
    assert.equal(first.year, 1999);
    assert.equal(first.rootVersion, rootA);
    assert.equal(first.province, 35);
    assert.equal(first.prefecture, 347);
    assert.equal(first.county, 2871);
    assert.equal(first.scope000000.province, 1);
    assert.deepEqual(first.catalogueOnly, { province: 0, prefecture: 0, county: 0, total: 0 });
    assert.equal(calls.length, 1);
    assert.equal(calls[0].path, '/api/native-features-meta');
    assert.equal(calls[0].query, '?year=1999&level=province');
    assert.equal(calls.some((call) => call.path === '/api/native-features'), false);

    // Returned value is cloned; the TTL cache is not mutated by caller edits.
    first.scope000000.province = 99;
    const cached = await atlasApi.fetchNativeLevelCounts(1999, undefined);
    assert.equal(cached.scope000000.province, 1);
    assert.equal(calls.length, 1);

    // Root switch clears the counts cache; same year under new root refetches.
    atlasApi.setNativeRootVersion(rootB);
    mockRoot = rootB;
    const switched = await atlasApi.fetchNativeLevelCounts(1999, undefined);
    assert.equal(switched.rootVersion, rootB);
    assert.equal(switched.province, 35);
    assert.equal(calls.length, 2);

    // Per-root/per-year isolation: 1960 fetches once; repeating 1999 stays cache-only.
    const y1960 = await atlasApi.fetchNativeLevelCounts(1960, undefined);
    assert.equal(y1960.province, 31);
    assert.equal(y1960.prefecture, 283);
    assert.equal(y1960.county, 2238);
    assert.equal(y1960.catalogueOnly.county, 205);
    assert.equal(calls.length, 3);
    await atlasApi.fetchNativeLevelCounts(1999, undefined);
    assert.equal(calls.length, 3);

    // Payload root mismatch is rejected as stale_root_version and recovers after refresh.
    atlasApi.setNativeRootVersion(rootC);
    mockRoot = rootA;
    await assert.rejects(
      () => atlasApi.fetchNativeLevelCounts(1960, undefined),
      (error) => error && error.code === 'stale_root_version',
    );
    mockRoot = rootC;
    const recovered = await atlasApi.fetchNativeLevelCounts(1960, undefined);
    assert.equal(recovered.rootVersion, rootC);
    assert.equal(recovered.county, 2238);

    // Late response from an older root binding is rejected after root switch.
    atlasApi.setNativeRootVersion(rootD);
    mockRoot = rootD;
    let releaseLate = null;
    globalThis.fetch = async (url, init = {}) => {
      const u = new URL(typeof url === 'string' ? url : url.url, 'http://localhost');
      if (u.pathname === '/api/native-features-meta' && u.searchParams.get('level')) {
        return new Promise((resolve) => {
          releaseLate = () => resolve(new Response(JSON.stringify(makeCountsPayload(1999, { rootVersion: rootD })), {
            status: 200, headers: { 'Content-Type': 'application/json' },
          }));
        });
      }
      throw new Error(`unexpected fetch ${u.pathname}`);
    };
    const latePromise = atlasApi.fetchNativeLevelCounts(1999, undefined);
    await waitFor(() => Boolean(releaseLate), 'late root fetch');
    atlasApi.setNativeRootVersion(rootE);
    releaseLate();
    await assert.rejects(
      () => latePromise,
      (error) => error && (error.code === 'stale_root_version' || error.name === 'AbortError'),
    );

    // Abort cancellation rejects; the next call on a fresh root succeeds.
    const rootF = '6'.repeat(64);
    atlasApi.setNativeRootVersion(rootF);
    let fetchStarted = false;
    globalThis.fetch = async (url, init = {}) => {
      const u = new URL(typeof url === 'string' ? url : url.url, 'http://localhost');
      if (u.pathname === '/api/native-features-meta' && u.searchParams.get('level')) {
        fetchStarted = true;
        return new Promise((resolve, reject) => {
          const fail = () => reject(Object.assign(new Error('aborted'), { name: 'AbortError' }));
          if (init.signal?.aborted) { fail(); return; }
          init.signal?.addEventListener('abort', fail, { once: true });
        });
      }
      throw new Error(`unexpected fetch ${u.pathname}`);
    };
    const controller = new AbortController();
    const aborted = atlasApi.fetchNativeLevelCounts(1999, controller.signal);
    await waitFor(() => fetchStarted, 'abortable fetch');
    controller.abort();
    await assert.rejects(
      () => aborted,
      (error) => error && (error.aborted === true || error.name === 'AbortError'),
    );

    const rootG = '7'.repeat(64);
    atlasApi.setNativeRootVersion(rootG);
    globalThis.fetch = async (url) => {
      const u = new URL(typeof url === 'string' ? url : url.url, 'http://localhost');
      if (u.pathname === '/api/native-features-meta' && u.searchParams.get('level')) {
        return new Response(JSON.stringify(makeCountsPayload(2026, { rootVersion: rootG })), {
          status: 200, headers: { 'Content-Type': 'application/json' },
        });
      }
      throw new Error(`unexpected fetch ${u.pathname}`);
    };
    const resumed = await atlasApi.fetchNativeLevelCounts(2026, undefined);
    assert.equal(resumed.province, 34);
    assert.equal(resumed.prefecture, 345);
    assert.equal(resumed.county, 2854);
    assert.equal(resumed.scope000000.county, 1);
  } finally {
    globalThis.fetch = previousFetch;
  }
});

test('Atlas native counts: 1999 buttons read year-index records and expose carrier/catalogue/drawing policy', async () => {
  const source = fs.readFileSync(new URL('../src/views/Atlas.vue', import.meta.url), 'utf8');
  assert.match(source, /fetchNativeLevelCounts/);
  assert.doesNotMatch(source, /catalog\.value\?\.levels\?\.\[key\]/);
  assert.match(source, /仅名录/);
  const template = source.match(/<template>([\s\S]*?)<\/template>/)?.[1] || '';
  assert.doesNotMatch(template, /native year index|R2/i);
  assert.doesNotMatch(template, /基底统计|00 载体|实际绘图/);

  const app = createAtlas('/atlas/?year=1999&level=province');
  await app.api.boot();
  await settleCounts(app.state);
  assert.deepEqual(
    ['province', 'prefecture', 'county'].map((key) => app.api.helpers.levelCount(key)),
    [35, 347, 2871],
  );
  assert.equal(app.api.helpers.levelCount('province') === 34, false);
  assert.match(app.api.helpers.levelButtonTitle('province'), /记录 35 条/);
  assert.doesNotMatch(app.api.helpers.levelButtonTitle('province'), /00 载体/);
  assert.equal(app.api.helpers.countSummary({ province: 0, prefecture: 0, county: 384 }), '省级 0 / 地级 0 / 县级 384');
  assert.equal(app.api.helpers.countSummary(null), '未提供');
  assert.equal(app.api.helpers.countSummary(makeCounts(1949).catalogueOnly), '省级 0 / 地级 0 / 县级 384');
  assert.equal(app.api.helpers.countSummary(makeCounts(1960).catalogueOnly), '省级 0 / 地级 0 / 县级 205');
  assert.equal(app.api.helpers.countSummary(makeCounts(1999).scope000000), '省级 1 / 地级 1 / 县级 1');
  assert.equal(app.api.helpers.countSummary(makeCounts(2026).scope000000), '省级 0 / 地级 0 / 县级 1');
});

test('Atlas native counts: failure hides old catalog counts; late year response cannot overwrite current year', async () => {
  const failed = createAtlas('/atlas/?year=1999&level=province', {
    countsHook: async () => { throw new Error('counts unavailable'); },
  });
  await failed.api.boot();
  await settleCounts(failed.state);
  assert.equal(failed.api.helpers.levelCount('province'), null);
  assert.equal(failed.api.helpers.nativeCountsInfo(), null);
  assert.ok(failed.state.nativeCountsError.value);
  assert.equal(failed.state.features.value.length, 3, 'map still loads without count metadata');

  const pending = new Map();
  const late = createAtlas('/atlas/?year=1999&level=province', {
    allowYear2000: true,
    countsHook: (year) => new Promise((resolve) => pending.set(year, resolve)),
  });
  const bootPromise = late.api.boot();
  await waitFor(() => pending.has(1999), '1999 counts request');
  await bootPromise;
  late.api.setYear(2000);
  await waitFor(() => pending.has(2000), '2000 counts request');
  pending.get(2000)(makeCounts(2000));
  await waitFor(() => !late.state.nativeCountsLoading.value, '2000 counts resolve');
  assert.equal(late.api.helpers.levelCount('province'), 35);
  assert.equal(late.state.nativeLevelCounts.value.year, 2000);

  pending.get(1999)(makeCounts(1999, { province: 999, prefecture: 999, county: 999 }));
  await new Promise((resolve) => setTimeout(resolve, 5));
  assert.equal(late.state.nativeLevelCounts.value.year, 2000);
  assert.equal(late.api.helpers.levelCount('province'), 35);
  assert.equal(late.api.helpers.levelCount('county'), 2871);
});

test('Atlas native counts: root switch drops old-root counts instead of displaying them under new root', async () => {
  const app = createAtlas('/atlas/?year=1999&level=province');
  await app.api.boot();
  await settleCounts(app.state);
  assert.equal(app.state.nativeContract.value.rootVersion, ROOT);
  assert.equal(app.api.helpers.levelCount('province'), 35);

  app.setFetchHook(async ({ result }) => ({
    ...result,
    rootVersion: ROOT2,
    features: result.features.slice(0, 2),
  }));
  await app.api.loadFeatures({ force: true });
  await settle(app.state);
  assert.equal(app.state.nativeContract.value.rootVersion, ROOT2);
  assert.equal(app.api.helpers.nativeCountsInfo(), null, 'old-root counts must not show under new root');
  assert.equal(app.api.helpers.levelCount('province'), null);
});

function createHome({ countsHook = null, featuresHook = null, downloadHook = null } = {}) {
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
    maritimePaths, maritimeSegments, resolveUnitSummaryView,
    watch: () => {},
    onMounted: (fn) => lifecycle.mounted.push(fn),
    onBeforeUnmount: (fn) => lifecycle.unmounted.push(fn),
    AbortController,
    setTimeout, clearTimeout, console, URL, URLSearchParams,
    fetchNativeLevelCounts: async (value, signal) => {
      fetchCalls.push(`counts:${Number(value)}`);
      if (typeof countsHook === 'function') return await countsHook(Number(value), signal);
      return makeCounts(Number(value));
    },
    fetch: async (url) => {
      const u = new URL(url, 'http://localhost');
      fetchCalls.push(`${u.pathname}${u.search}`);
      if (u.pathname === '/api/catalog') throw new Error('legacy catalog must not be fetched');
      if (u.pathname === '/api/files') {
        if (typeof downloadHook === 'function') return await downloadHook(u);
        return {
          ok: true,
          headers: { get: (name) => (String(name).toLowerCase() === 'x-ctamap-precision' ? 'native' : '') },
          async json() {
            return {
              precision: 'native',
              files: [{ year: 1999, formats: { gpkg: { size: 1 }, shp: { size: 1 }, kml: { size: 1 }, geojson: { size: 1 } } }],
              scope: { availableYears: [1999] },
            };
          },
        };
      }
      if (u.pathname === '/api/features') {
        const year = Number(u.searchParams.get('year'));
        const features = typeof featuresHook === 'function'
          ? await featuresHook(year)
          : [
            makeFeature(0, year),
            { ...makeFeature(1, year), properties: { ...makeFeature(1, year).properties, name: '不统计', identity: { isCarrier: true } } },
            { ...makeFeature(1, year), geometry: { type: 'Point', coordinates: [116, 39] } },
            { ...makeFeature(2, year), geometry: { type: 'Polygon', coordinates: [] } },
            { ...makeFeature(2, year), geometry: null },
          ];
        return { ok: true, async json() { return { type: 'FeatureCollection', features }; } };
      }
      throw new Error(`unexpected fetch ${u.pathname}`);
    },
  };
  host.__lifecycle = lifecycle;
  const context = vm.createContext(host);
  const expose = `\n;globalThis.__home = {
    loadYear, loadNativeStats, loadDownloadContract,
    unmount: () => { for (const fn of __lifecycle.unmounted) fn() },
    state: { year, format, stats, statsLoading, statsError, loading, error, features, count,
      downloadState, downloadInfo, downloadError, downloadYears, downloadYearAvailable,
      currentDownloadFile, currentFormatMeta, downloadUrl, downloadStatusText },
    helpers: {
      unitSummaryView: () => unitSummaryView.value,
      unitSummaryLevels: () => unitSummaryLevels.value,
      unitSpecialTotal: () => unitSpecialTotal.value,
      formatUnitCount: (value) => formatUnitCount(value),
      downloadAvailableFormats: () => downloadAvailableFormats.value,
    }
  };`;
  vm.runInContext(script + expose, context, { filename: 'Home.vue#script-setup' });
  return { api: context.__home, state: context.__home.state, fetchCalls };
}

test('Home unit summary: reliable legal unit counts and no internal record copy', async () => {
  const source = fs.readFileSync(new URL('../src/views/Home.vue', import.meta.url), 'utf8');
  assert.doesNotMatch(source, /fetch\(\s*[`'"]\/api\/catalog/);
  assert.match(source, /fetchNativeLevelCounts/);
  assert.match(source, /resolveUnitSummaryView/);
  assert.match(source, /stats-values/);
  assert.doesNotMatch(source, /基底原始精度统计|地图实绘|00 载体|仅名录|stats-policy/);

  const home = createHome();
  await home.api.loadYear(1999);
  await waitFor(() => !home.state.statsLoading.value && !home.state.loading.value, 'Home 1999 load');
  assert.equal(home.state.stats.value.year, 1999);
  assert.equal(home.state.stats.value.province, 35);
  assert.equal(home.state.stats.value.prefecture, 347);
  assert.equal(home.state.stats.value.county, 2871);
  assert.equal(home.state.statsError.value, false);
  assert.equal(home.state.count.value, 1, 'only drawable polygon counts: carrier 不统计 and empty/Point geometries are excluded');
  assert.equal(home.fetchCalls.some((entry) => entry.includes('/api/catalog')), false);
  home.state.year.value = 1999;
  assert.deepEqual({ ...home.api.helpers.unitSummaryLevels() }, { province: 34, prefecture: 331, county: 2858 });
  assert.equal(home.api.helpers.unitSpecialTotal(), 30);
  assert.equal(home.api.helpers.formatUnitCount(1961), '1,961');
  home.state.year.value = 1961;
  assert.deepEqual({ ...home.api.helpers.unitSummaryLevels() }, { province: 31, prefecture: 268, county: 2125 });
});

test('Home stats: failure marks unavailable without old numbers; late earlier-year response is ignored', async () => {
  const failed = createHome({ countsHook: async () => { throw new Error('stats unavailable'); } });
  await failed.api.loadYear(1999);
  await waitFor(() => !failed.state.statsLoading.value, 'Home failed stats');
  assert.equal(failed.state.stats.value, null);
  assert.equal(failed.state.statsError.value, true);
  assert.equal(failed.state.loading.value, false);
  assert.equal(failed.fetchCalls.some((entry) => entry.includes('/api/catalog')), false);

  const pending = new Map();
  const late = createHome({
    countsHook: (year) => new Promise((resolve) => pending.set(year, resolve)),
  });
  const first = late.api.loadYear(1999);
  await waitFor(() => pending.has(1999), 'Home 1999 stats request');
  const second = late.api.loadYear(1960);
  await waitFor(() => pending.has(1960), 'Home 1960 stats request');
  pending.get(1960)(makeCounts(1960));
  await second;
  await waitFor(() => !late.state.statsLoading.value && late.state.stats.value?.year === 1960, 'Home 1960 stats');
  pending.get(1999)(makeCounts(1999, { province: 999, prefecture: 999, county: 999 }));
  await first;
  await new Promise((resolve) => setTimeout(resolve, 5));
  assert.equal(late.state.stats.value.year, 1960);
  assert.equal(late.state.stats.value.province, 31);
  assert.equal(late.state.stats.value.prefecture, 283);
  assert.equal(late.state.stats.value.county, 2238);
  assert.equal(late.state.statsError.value, false);
});


test('native level counts API: bound root A recovers to server root B on the next normal call without manual rebind', async () => {
  const rootA = '8'.repeat(64);
  const rootB = '9'.repeat(64);
  const previousFetch = globalThis.fetch;
  let serverRoot = rootA;
  let malformed1960 = false;
  const metaCalls = [];
  globalThis.fetch = async (url) => {
    const u = new URL(typeof url === 'string' ? url : url.url, 'http://localhost');
    if (u.pathname !== '/api/native-features-meta') throw new Error(`unexpected fetch ${u.pathname}`);
    const level = u.searchParams.get('level');
    const year = Number(u.searchParams.get('year') || 1999);
    metaCalls.push({ level, year, root: serverRoot });
    if (!level) {
      const response = {
        ...META,
        rootVersion: serverRoot,
        fullCoverage: false,
        partial: true,
        previewOnly: false,
        coverage: { ...META.coverage, complete: false, fullCoverage: false, notNationwide: true },
      };
      return new Response(JSON.stringify(response), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }
    if (malformed1960 && year === 1960) {
      return new Response(JSON.stringify({ ok: true, rootVersion: serverRoot }), {
        status: 200, headers: { 'Content-Type': 'application/json' },
      });
    }
    return new Response(JSON.stringify(makeCountsPayload(year, { rootVersion: serverRoot })), {
      status: 200, headers: { 'Content-Type': 'application/json' },
    });
  };
  try {
    atlasApi.setNativeRootVersion('');
    const first = await atlasApi.fetchNativeLevelCounts(1999, undefined);
    assert.equal(first.rootVersion, rootA);
    assert.equal(first.province, 35);
    assert.equal(first.county, 2871);

    // Server switches roots while the client still has A bound (normal Home path).
    serverRoot = rootB;
    await assert.rejects(
      () => atlasApi.fetchNativeLevelCounts(1960, undefined),
      (error) => error && error.code === 'stale_root_version',
    );

    // No manual setNativeRootVersion / external Atlas prepare: next normal call
    // observes B through the shared meta cache/epoch and adopts it.
    const next = await atlasApi.fetchNativeLevelCounts(1999, undefined);
    assert.equal(next.rootVersion, rootB);
    assert.equal(next.province, 35);
    assert.equal(next.prefecture, 347);
    assert.equal(next.county, 2871);
    assert.equal(metaCalls.some((call) => call.level === null && call.root === rootB), true);

    // A malformed response is discarded and cannot poison the valid cache.
    malformed1960 = true;
    await assert.rejects(() => atlasApi.fetchNativeLevelCounts(1960, undefined));
    malformed1960 = false;
    const recovered = await atlasApi.fetchNativeLevelCounts(1960, undefined);
    assert.equal(recovered.rootVersion, rootB);
    assert.equal(recovered.province, 31);
    assert.equal(recovered.catalogueOnly.county, 205);
  } finally {
    globalThis.fetch = previousFetch;
  }
});


function downloadListingResponse(payload, precisionHeader = 'native') {
  return {
    ok: true,
    headers: { get: (name) => (String(name).toLowerCase() === 'x-ctamap-precision' ? precisionHeader : '') },
    async json() { return payload; },
  };
}

test('Home download entry uses real /api/files annual contract: 2026 disabled prompt, 1999 formats live', async () => {
  const source = fs.readFileSync(new URL('../src/views/Home.vue', import.meta.url), 'utf8');
  const template = source.match(/<template>([\s\S]*?)<\/template>/)?.[1] || '';
  assert.doesNotMatch(template, /native year index|R2|scope/i);
  assert.match(template, /stats-values/);
  assert.doesNotMatch(template, /基底原始精度统计|基底统计|00 载体|仅名录|地图实绘|实际绘图/);
  assert.doesNotMatch(source, /\/api\/download\?year=\$\{year\}&format=\$\{format\}/);
  assert.match(source, /fetch\('\/api\/files'/);
  assert.match(source, /downloadUrl/);
  assert.match(source, /disabled/);

  const home = createHome({
    downloadHook: async () => downloadListingResponse({
      precision: 'native',
      files: [{ year: 1999, formats: { gpkg: { size: 1 } } }],
      scope: { availableYears: [1999] },
    }),
  });
  await home.api.loadDownloadContract();
  assert.equal(home.state.downloadState.value, 'ready');
  assert.equal(home.state.year.value, 2026);
  assert.equal(home.state.downloadYearAvailable.value, false);
  assert.equal(home.state.downloadUrl.value, '');
  assert.match(home.state.downloadStatusText.value, /2026 年数据暂未开放下载/);
  assert.match(home.state.downloadStatusText.value, /1999/);
  assert.equal(home.fetchCalls.some((entry) => entry.includes('/api/download')), false);

  home.state.year.value = 1999;
  assert.equal(home.state.downloadYearAvailable.value, true);
  assert.equal(home.state.downloadUrl.value, '/api/download?year=1999&format=gpkg');
  assert.equal(home.state.downloadStatusText.value, '');
  assert.equal(home.state.currentFormatMeta.value?.size, 1);

  home.state.format.value = 'shp';
  assert.equal(home.state.downloadUrl.value, '');
  assert.match(home.state.downloadStatusText.value, /Shapefile/);
  home.state.format.value = 'gpkg';
  assert.equal(home.state.downloadUrl.value, '/api/download?year=1999&format=gpkg');
  assert.equal(home.fetchCalls.some((entry) => entry.startsWith('/api/catalog')), false);
});

test('Home download entry does not guess a link while loading or on error; complete listing falls back to real file years', async () => {
  let release;
  const pending = createHome({
    downloadHook: () => new Promise((resolve) => { release = resolve; }),
  });
  const loadPromise = pending.api.loadDownloadContract();
  assert.equal(pending.state.downloadState.value, 'loading');
  pending.state.year.value = 1999;
  assert.equal(pending.state.downloadUrl.value, '');
  assert.match(pending.state.downloadStatusText.value, /读取/);
  await waitFor(() => typeof release === 'function', 'download listing pending');
  release(downloadListingResponse({
    precision: 'native',
    files: [{ year: 1999, formats: { gpkg: { size: 1 } } }],
    scope: { availableYears: [1999] },
  }));
  await loadPromise;
  assert.equal(pending.state.downloadState.value, 'ready');
  assert.equal(pending.state.downloadUrl.value, '/api/download?year=1999&format=gpkg');

  const failed = createHome({
    downloadHook: async () => { throw new Error('files unavailable'); },
  });
  await failed.api.loadDownloadContract();
  assert.equal(failed.state.downloadState.value, 'error');
  failed.state.year.value = 1999;
  assert.equal(failed.state.downloadUrl.value, '');
  assert.match(failed.state.downloadStatusText.value, /暂不可用/);

  // Complete /api/files listings may omit scope: available years come from real rows.
  const complete = createHome({
    downloadHook: async () => downloadListingResponse({
      precision: 'native',
      files: [{ year: 2026, formats: { gpkg: { size: 2 } } }],
    }),
  });
  await complete.api.loadDownloadContract();
  assert.equal(complete.state.downloadState.value, 'ready');
  assert.equal(complete.state.downloadYears.value.join(','), '2026');
  assert.equal(complete.state.year.value, 2026);
  assert.equal(complete.state.downloadUrl.value, '/api/download?year=2026&format=gpkg');
});


test('Home real native-annual listing: top-level bytes/url GPKG is live for 1960/1999, missing/invalid direct metadata stays disabled', async () => {
  const source = fs.readFileSync(new URL('../src/views/Home.vue', import.meta.url), 'utf8');
  assert.doesNotMatch(source, /\/api\/download\?year=\$\{year\}&format=\$\{format\}/);

  const realListing = {
    precision: 'native',
    files: [
      {
        year: 1960,
        bytes: 100880384,
        version: 'native-annual',
        url: '/api/download?year=1960',
        formats: {
          shp: { size: 74192808 },
          kml: { size: 94234626 },
          geojson: { size: 95204019 },
        },
      },
      {
        year: 1999,
        bytes: 112000000,
        version: 'native-annual',
        url: '/api/download?year=1999',
        formats: {
          shp: { size: 81000000 },
          kml: { size: 90000000 },
          geojson: { size: 91000000 },
        },
      },
    ],
    scope: { kind: 'verified-years', complete: false, availableYears: [1960, 1999], yearCount: 2 },
  };
  const home = createHome({
    downloadHook: async () => downloadListingResponse(realListing),
  });
  await home.api.loadDownloadContract();
  assert.equal(home.state.downloadState.value, 'ready');
  assert.equal(home.state.downloadYears.value.join(','), '1960,1999');
  assert.equal(home.state.year.value, 2026);
  assert.equal(home.state.downloadUrl.value, '');
  assert.match(home.state.downloadStatusText.value, /2026 年数据暂未开放下载/);

  home.state.year.value = 1999;
  assert.equal(home.state.downloadUrl.value, '/api/download?year=1999&format=gpkg');
  assert.equal(home.state.downloadStatusText.value, '');
  assert.equal(home.state.currentFormatMeta.value?.size, 112000000);

  home.state.year.value = 1960;
  assert.equal(home.state.downloadUrl.value, '/api/download?year=1960&format=gpkg');
  assert.equal(home.state.downloadStatusText.value, '');
  assert.equal(home.state.currentFormatMeta.value?.size, 100880384);
  home.state.format.value = 'shp';
  assert.equal(home.state.downloadUrl.value, '/api/download?year=1960&format=shp');
  home.state.format.value = 'geojson';
  assert.equal(home.state.downloadUrl.value, '/api/download?year=1960&format=geojson');

  // Malformed direct GPKG rows must stay unavailable: no bytes, zero bytes,
  // wrong site URL, or external URL must not be treated as a live link.
  const bad = createHome({
    downloadHook: async () => downloadListingResponse({
      precision: 'native',
      files: [
        { year: 1999, url: '/api/download?year=1999', formats: { shp: { size: 1 } } },
        { year: 1960, bytes: 0, url: '/api/download?year=1960', formats: { shp: { size: 1 } } },
      ],
      scope: { availableYears: [1960, 1999] },
    }),
  });
  await bad.api.loadDownloadContract();
  assert.equal(bad.state.downloadState.value, 'ready');
  bad.state.year.value = 1999;
  assert.equal(bad.state.downloadUrl.value, '');
  assert.match(bad.state.downloadStatusText.value, /GeoPackage/);
  bad.state.year.value = 1960;
  assert.equal(bad.state.downloadUrl.value, '');
  assert.match(bad.state.downloadStatusText.value, /GeoPackage/);

  const external = createHome({
    downloadHook: async () => downloadListingResponse({
      precision: 'native',
      files: [
        { year: 1999, bytes: 10, url: 'https://evil.example/api/download?year=1999', formats: { shp: { size: 1 } } },
        { year: 1960, bytes: 10, url: '/api/download?year=1998', formats: { kml: { size: 1 } } },
      ],
      scope: { availableYears: [1960, 1999] },
    }),
  });
  await external.api.loadDownloadContract();
  assert.equal(external.state.downloadState.value, 'ready');
  external.state.year.value = 1999;
  assert.equal(external.state.downloadUrl.value, '');
  assert.match(external.state.downloadStatusText.value, /GeoPackage/);
  external.state.year.value = 1960;
  assert.equal(external.state.downloadUrl.value, '');
  assert.match(external.state.downloadStatusText.value, /GeoPackage/);
});


// ---- r4 local small regressions: rapid year switches, close late responses, half-stream, Home real GPKG ----
function makeDeferred() {
  let resolve;
  const promise = new Promise((r) => { resolve = r; });
  return { promise, resolve };
}

function compareFixtureFeature(year, code = '110000') {
  return {
    type: 'Feature',
    properties: {
      featureId: `prov-${year}-${code}`, code, name: `合成省-${year}`,
      level: 'province', provinceCode: code, provinceName: `合成省-${year}`,
      year, kind: '省',
    },
    geometry: { type: 'Polygon', coordinates: [[[115, 39], [117, 39], [117, 41], [115, 41], [115, 39]]] },
  };
}

function makeCompareApi(state) {
  return {
    async prepareNativeFeatures() {
      return { rootVersion: state.rootVersion || ROOT };
    },
    async fetchCatalog(year) {
      const gate = state.catalogGate ? state.catalogGate(Number(year)) : null;
      if (gate) await gate.promise;
      const entry = { code: '110000', name: '甲省', count: 1, bbox: [114, 38, 118, 42] };
      return {
        year: Number(year), sourceYear: Number(year), inherited: false,
        levels: { province: [entry], prefecture: [], county: [] },
      };
    },
    async fetchReviews() { return []; },
    async fetchNativeFeatures(request, signal) {
      const rec = {
        year: Number(request.year), level: String(request.level), province: String(request.province),
        featureId: request.featureId == null ? '' : String(request.featureId), signal,
      };
      state.calls.push(rec);
      const gate = state.gateFor ? state.gateFor(rec) : null;
      if (gate && gate.promise) await gate.promise;
      if (gate?.ignoreAbort !== true && signal?.aborted) {
        const error = new Error('aborted');
        error.name = 'AbortError';
        error.aborted = true;
        throw error;
      }
      const features = state.featuresFor ? state.featuresFor(rec) : [compareFixtureFeature(rec.year)];
      return {
        year: rec.year, level: rec.level, province: rec.province, features,
        precision: 'native', warnings: [], catalogueOnlyIds: [], reviewedOverlay: null,
        historicalReference: false, precisionNote: '', rejected: false,
        rootVersion: state.rootVersion || ROOT, scope: 'native-test',
        fullCoverage: true, partial: false, coverage: null, overlay: null,
      };
    },
  };
}

function createCompare(mockApi, search = '?year=1999&to=2000&province=110000&level=province', options = [1999, 2000, 2001]) {
  const source = fs.readFileSync(new URL('../src/views/Compare.vue', import.meta.url), 'utf8');
  const match = source.match(/<script setup>([\s\S]*?)<\/script>/);
  if (!match) throw new Error('Compare.vue missing script setup');
  const script = match[1].replace(/^import[\s\S]*?from\s+['"][^'"]+['"];?[ 	]*$/gm, '');
  const loc = { search, href: `http://localhost/compare/${search}` };
  const events = [];
  const windowMock = {
    location: loc,
    history: {
      state: null,
      replaceState(state, _title, url) {
        this.state = state;
        const next = new URL(String(url), 'http://localhost');
        loc.href = next.href;
        loc.search = next.search;
      },
    },
    addEventListener() {}, removeEventListener() {},
    dispatchEvent(event) { events.push(event); return true; },
  };
  const watchers = [];
  const lifecycle = { mounted: [], unmounted: [] };
  const mocks = {
    computed: (fn) => ({ get value() { return fn(); } }),
    ref: (value) => ({ value }),
    shallowRef: (value) => ({ value }),
    watch: (sources, cb, opts) => { watchers.push({ sources, cb, opts }); return () => {}; },
    onMounted: (fn) => lifecycle.mounted.push(fn),
    onBeforeUnmount: (fn) => lifecycle.unmounted.push(fn),
    atlasApi: mockApi,
    project: (lon, lat) => {
      if (Array.isArray(lon)) return [Number(lon[0]), Number(lon[1])];
      return [Number(lon), Number(lat)];
    },
    maritimePaths,
    maritimeSegments,
    toRaw: (value) => value,
    window: windowMock,
    URLSearchParams, URL, AbortController,
    ResizeObserver: class { observe() {} disconnect() {} },
    setTimeout, clearTimeout,
    CustomEvent: class { constructor(type, init) { this.type = type; this.detail = init?.detail; } },
    getRememberedYear: () => null,
    latestYear: (list) => list[list.length - 1],
    loadYearOptions: async () => ({ ok: true, options: [...options] }),
    mergeYearOptions: (list, preserved) => [...new Set([...(list || []), ...(preserved || [])].filter(Number.isInteger))].sort((a, b) => a - b),
    preservedYearOptions: (a, b) => [a, b].filter(Number.isInteger),
    rememberSuccessfulYear: () => {},
    validYearValue: (value) => {
      if (value === null || value === undefined || value === '') return null;
      const n = Number(value);
      return Number.isInteger(n) && n >= 1949 && n <= 2026 ? n : null;
    },
    yearAvailabilityErrorText: (_error, fallback) => fallback || '年份列表暂不可用',
  };
  const factory = new Function(...Object.keys(mocks), `${script}\nreturn {
    year, to, province, level, yearLookup, data, sides, errors, catalog, loading,
    precisionInfo, shapes, initYearAvailability, handleScopeChange
  };`);
  const component = factory(...Object.values(mocks));
  return {
    ...component,
    mount() { for (const fn of lifecycle.mounted) fn(); },
    unmount() { for (const fn of lifecycle.unmounted) fn(); },
    triggerParams(changes) {
      const old = [component.year.value, component.to.value, component.province.value, component.level.value];
      for (const [key, value] of Object.entries(changes)) {
        if (key in component && component[key] && typeof component[key] === 'object' && 'value' in component[key]) {
          component[key].value = value;
        }
      }
      component.handleScopeChange(
        [component.year.value, component.to.value, component.province.value, component.level.value],
        old,
      );
    },
  };
}

test('Atlas rapid year switch keeps latest year and ignores late old-year response', async () => {
  const app = createAtlas('/atlas/?year=1999&level=province', { allowYear2000: true });
  await app.api.boot();
  await settle(app.state);
  const gate = makeDeferred();
  let captured2000 = false;
  app.setFetchHook(async ({ record, result }) => {
    if (record.level === 'province' && record.province === 'all' && record.year === 2000) {
      captured2000 = true;
      await gate.promise;
      return result;
    }
    return result;
  });
  const pending2000 = app.api.setYear(2000);
  await waitFor(() => captured2000, 'Atlas 2000 pending');
  const pending1999 = app.api.setYear(1999);
  await pending1999;
  await settle(app.state);
  assert.equal(app.state.year.value, 1999);
  assert.equal(app.state.featuresKey.value, '1999|province|all');
  assert.equal(app.state.features.value.every((f) => f.properties.year === 1999), true);
  gate.resolve();
  await pending2000;
  await settle(app.state);
  assert.equal(app.state.year.value, 1999);
  assert.equal(app.state.featuresKey.value, '1999|province|all');
  assert.equal(app.state.features.value.length, 3);
  assert.equal(app.state.features.value.every((f) => f.properties.year === 1999), true);
  assert.equal(app.state.features.value.some((f) => f.properties.year === 2000), false);
});

test('Atlas unmount drops a late feature response after close', async () => {
  const app = createAtlas('/atlas/?year=1999&level=province');
  const gate = makeDeferred();
  let started = false;
  app.setFetchHook(async ({ record, result }) => {
    if (record.level === 'province' && record.province === 'all' && record.year === 1999) {
      started = true;
      await gate.promise;
      return result;
    }
    return result;
  });
  const bootPromise = app.api.boot();
  await waitFor(() => started, 'Atlas feature pending');
  app.api.unmount();
  gate.resolve();
  await bootPromise;
  await new Promise((resolve) => setTimeout(resolve, 5));
  assert.equal(app.state.features.value.length, 0, 'late response must not commit after unmount');
  assert.equal(app.state.featuresKey.value, '');
});

test('Compare rapid year switch keeps latest pair and ignores aborted old responses', async () => {
  const state = { rootVersion: ROOT, calls: [], gateFor: null };
  const api = makeCompareApi(state);
  const cmp = createCompare(api);
  cmp.mount();
  await waitFor(() => cmp.yearLookup.value === 'ok' && !cmp.loading.value
    && cmp.data.value[0]?.some((f) => f.properties.year === 1999)
    && cmp.data.value[1]?.some((f) => f.properties.year === 2000), 'Compare initial pair');
  const oldGates = [];
  state.gateFor = (rec) => {
    if (rec.level === 'province' && (rec.year === 2000 || rec.year === 2001) && oldGates.length < 4) {
      const deferred = makeDeferred();
      oldGates.push({ rec, deferred });
      return { promise: deferred.promise, ignoreAbort: true };
    }
    return null;
  };
  cmp.triggerParams({ year: 2000, to: 2001 });
  await waitFor(() => oldGates.length >= 2, 'Compare old pair pending');
  state.gateFor = null;
  cmp.triggerParams({ year: 2001, to: 1999 });
  await waitFor(() => !cmp.loading.value
    && cmp.data.value[0]?.some((f) => f.properties.year === 2001)
    && cmp.data.value[1]?.some((f) => f.properties.year === 1999), 'Compare latest pair');
  assert.equal(cmp.precisionInfo.value.map((info) => info.year).join(','), '2001,1999');
  assert.equal(oldGates.every(({ rec }) => rec.signal?.aborted === true), true);
  for (const { deferred } of oldGates) deferred.resolve();
  await new Promise((resolve) => setTimeout(resolve, 10));
  assert.equal(cmp.errors.value.length, 0);
  assert.equal(cmp.data.value[0].every((f) => f.properties.year === 2001), true);
  assert.equal(cmp.data.value[1].every((f) => f.properties.year === 1999), true);
  assert.equal(cmp.precisionInfo.value.map((info) => info.year).join(','), '2001,1999');
  assert.equal(cmp.shapes.value[0].length > 0 && cmp.shapes.value[1].length > 0, true);
});

test('Compare unmount drops a late response after close', async () => {
  const state = { rootVersion: ROOT, calls: [], gateFor: null };
  const api = makeCompareApi(state);
  const cmp = createCompare(api);
  cmp.mount();
  await waitFor(() => cmp.yearLookup.value === 'ok' && !cmp.loading.value
    && cmp.data.value[0]?.length > 0 && cmp.data.value[1]?.length > 0, 'Compare ready before close');
  const gate = makeDeferred();
  const catalogGate = makeDeferred();
  let pending = 0;
  let catalogPending = 0;
  state.catalogGate = () => {
    catalogPending += 1;
    return { promise: catalogGate.promise };
  };
  state.gateFor = (rec) => {
    if (rec.level === 'province') {
      pending += 1;
      return { promise: gate.promise, ignoreAbort: true };
    }
    return null;
  };
  cmp.triggerParams({ year: 2000, to: 2001 });
  await waitFor(() => pending >= 2 && catalogPending >= 2, 'Compare requests pending before close');
  cmp.unmount();
  gate.resolve();
  catalogGate.resolve();
  await new Promise((resolve) => setTimeout(resolve, 10));
  assert.equal(cmp.data.value[0].length, 0, 'late left response must not commit after close');
  assert.equal(cmp.data.value[1].length, 0, 'late right response must not commit after close');
  assert.equal(cmp.errors.value.length, 0);
  assert.equal(cmp.catalog.value[0], null);
  assert.equal(cmp.catalog.value[1], null);
});

test('Home unmount drops late feature and stats responses after close', async () => {
  const featureGate = makeDeferred();
  const statsGate = makeDeferred();
  let featureCalls = 0;
  let statsCalls = 0;
  const home = createHome({
    featuresHook: async (year) => {
      featureCalls += 1;
      await featureGate.promise;
      return [makeFeature(0, year)];
    },
    countsHook: async (year) => {
      statsCalls += 1;
      await statsGate.promise;
      return makeCounts(year);
    },
  });
  const loadPromise = home.api.loadYear(1999);
  await waitFor(() => featureCalls === 1 && statsCalls === 1, 'Home pending requests');
  home.api.unmount();
  featureGate.resolve();
  statsGate.resolve();
  await loadPromise;
  await new Promise((resolve) => setTimeout(resolve, 10));
  assert.equal(home.state.features.value.length, 0, 'late Home features must not commit after close');
  assert.equal(home.state.stats.value, null, 'late Home stats must not commit after close');
  assert.equal(home.state.statsError.value, false);
  assert.equal(home.state.error.value, '');
});

test('first-paint stream interruption after partial rejects, keeps zero cache, retry fetches full body', async () => {
  resetCaches();
  const previousFetch = globalThis.fetch;
  const features = [makeFeature(0, 2003), makeFeature(1, 2003), makeFeature(2, 2003)];
  const meta = makeMeta({ year: 2003 });
  const body = streamedBody({ features, meta });
  const lines = body.split('\n');
  const firstPart = encoder.encode(`${lines[0]}\n${lines[1]}\n`);
  let controllerRef = null;
  const headers = {
    'Content-Type': 'application/json; charset=utf-8',
    'X-CTAmap-Root-Version': ROOT,
    'X-CTAmap-Immutable-Revision': revOf(ROOT),
  };
  const interruptedFetch = async (_url, init = {}) => {
    const stream = new ReadableStream({
      start(controller) {
        controllerRef = controller;
        controller.enqueue(firstPart);
      },
    });
    const abortError = Object.assign(new Error('aborted'), { name: 'AbortError', aborted: true });
    const onAbort = () => {
      try { controllerRef.error(abortError); } catch { /* already closed */ }
    };
    if (init.signal?.aborted) onAbort();
    else init.signal?.addEventListener('abort', onAbort, { once: true });
    return new Response(stream, { status: 200, headers });
  };
  globalThis.fetch = interruptedFetch;
  try {
    const aborter = new AbortController();
    const partials = [];
    const pending = requestNativeImmutable({
      url: URL_ALL,
      params: { year: 2003, level: 'province', province: 'all', rootVersion: ROOT, anonymous: true },
      fetchImpl: interruptedFetch,
      onPartial: (partial) => {
        partials.push(partial.features.length);
        if (partials.length === 1) aborter.abort();
      },
    }, aborter.signal);
    await assert.rejects(
      () => pending,
      (error) => error && (error.aborted === true || error.name === 'AbortError'),
    );
    assert.deepEqual(partials, [1]);
    assert.equal(cacheStore.map.size, 0, 'interrupted first paint leaves no half-package in cache');

    const retryHeaders = [];
    const progress = [];
    const retried = await requestNativeImmutable({
      url: URL_ALL,
      params: { year: 2003, level: 'province', province: 'all', rootVersion: ROOT, anonymous: true },
      fetchImpl: async (_url, init) => {
        retryHeaders.push(init.headers?.['If-None-Match'] || '');
        return streamResponse(body, { headers });
      },
      onPartial: (partial) => progress.push(partial.features.length),
    });
    assert.equal(retryHeaders.every((value) => value === ''), true, 'retry must not reuse partial/cache');
    assert.deepEqual(progress, [1, 2, 3]);
    assert.equal(retried.features.length, 3);
    assert.equal(cacheStore.map.size, 1);
    const storedText = new TextDecoder().decode([...cacheStore.map.values()][0].body);
    assert.equal(sha(storedText), sha(body));
  } finally {
    globalThis.fetch = previousFetch;
  }
});

test('Home actual 1999 single-year and future two-year top-level GPKG listings are live', async () => {
  const row1999 = {
    year: 1999,
    bytes: 112000000,
    version: 'native-annual',
    url: '/api/download?year=1999',
    formats: {
      shp: { size: 81000000 },
      kml: { size: 90000000 },
      geojson: { size: 91000000 },
    },
  };
  const row1960 = {
    year: 1960,
    bytes: 100880384,
    version: 'native-annual',
    url: '/api/download?year=1960',
    formats: {
      shp: { size: 74192808 },
      kml: { size: 94234626 },
      geojson: { size: 95204019 },
    },
  };
  // Actual single-year 1999 listing: body has files only (header carries native precision).
  const single = createHome({
    downloadHook: async () => downloadListingResponse({
      files: [row1999],
      scope: { kind: 'verified-years', complete: false, availableYears: [1999], yearCount: 1 },
    }),
  });
  await single.api.loadDownloadContract();
  assert.equal(single.state.downloadState.value, 'ready');
  assert.equal(single.state.year.value, 2026);
  assert.equal(single.state.downloadUrl.value, '');
  assert.match(single.state.downloadStatusText.value, /2026 年数据暂未开放下载/);
  single.state.year.value = 1999;
  assert.equal(single.state.downloadUrl.value, '/api/download?year=1999&format=gpkg');
  assert.equal(single.state.downloadStatusText.value, '');
  assert.equal(single.state.currentFormatMeta.value?.size, 112000000);

  // Future two-year 1960/1999 listing keeps real top-level GPKG for both years
  // and real ZIP formats; no synthetic formats.gpkg is required.
  const future = createHome({
    downloadHook: async () => downloadListingResponse({
      files: [row1960, row1999],
      scope: { kind: 'verified-years', complete: false, availableYears: [1960, 1999], yearCount: 2 },
    }),
  });
  await future.api.loadDownloadContract();
  assert.equal(future.state.downloadYears.value.join(','), '1960,1999');
  future.state.year.value = 1960;
  assert.equal(future.state.downloadUrl.value, '/api/download?year=1960&format=gpkg');
  assert.equal(future.state.currentFormatMeta.value?.size, 100880384);
  future.state.format.value = 'shp';
  assert.equal(future.state.downloadUrl.value, '/api/download?year=1960&format=shp');
  future.state.year.value = 1999;
  future.state.format.value = 'gpkg';
  assert.equal(future.state.downloadUrl.value, '/api/download?year=1999&format=gpkg');
  future.state.format.value = 'geojson';
  assert.equal(future.state.downloadUrl.value, '/api/download?year=1999&format=geojson');
  assert.equal(future.fetchCalls.some((entry) => entry.startsWith('/api/catalog')), false);
});


test('Atlas close late old load never rewrites a new route or emits old url-change', async () => {
  const app = createAtlas('/atlas/?year=1999&level=province');
  const gate = makeDeferred();
  let started = false;
  app.setFetchHook(async ({ record, result }) => {
    if (record.level === 'province' && record.province === 'all' && record.year === 1999) {
      started = true;
      await gate.promise;
      return result;
    }
    return result;
  });
  const bootPromise = app.api.boot();
  await waitFor(() => started, 'Atlas old load pending before close');
  app.api.unmount();
  const newRoute = '/atlas/?year=2000&level=province&province=110000&featureId=prov-late-new';
  app.navigateTo(newRoute);
  const historyBefore = app.historyCalls.length;
  const eventsBefore = app.events.length;
  gate.resolve();
  await bootPromise;
  await new Promise((resolve) => setTimeout(resolve, 10));
  assert.equal(app.historyCalls.length, historyBefore, 'late old response must not call replaceState');
  assert.equal(app.events.slice(eventsBefore).includes('ctamap:url-change'), false, 'late old response must not emit url-change');
  assert.equal(app.currentUrl(), `http://localhost${newRoute}`);
  assert.equal(app.state.features.value.length, 0);
});

test('Atlas close filters late boot rejection and catch without touching new route or state', async () => {
  const bootGate = makeDeferred();
  let yearsStarted = false;
  const bootApp = createAtlas('/atlas/?year=1999&level=province', {
    yearsHook: async () => {
      yearsStarted = true;
      await bootGate.promise;
      throw new Error('late years failure');
    },
  });
  const bootPromise = bootApp.api.boot();
  await waitFor(() => yearsStarted, 'Atlas boot pending');
  bootApp.api.unmount();
  const route = '/atlas/?year=2000&level=province&province=110000&featureId=boot-late-new';
  bootApp.navigateTo(route);
  const historyBefore = bootApp.historyCalls.length;
  const eventsBefore = bootApp.events.length;
  bootGate.resolve();
  await bootPromise;
  await new Promise((resolve) => setTimeout(resolve, 10));
  assert.equal(bootApp.state.yearsWarning.value, '', 'late boot rejection must not set yearsWarning');
  assert.equal(bootApp.historyCalls.length, historyBefore);
  assert.equal(bootApp.events.slice(eventsBefore).includes('ctamap:url-change'), false);
  assert.equal(bootApp.currentUrl(), `http://localhost${route}`);

  const catalogGate = makeDeferred();
  let catalogStarted = false;
  const catchApp = createAtlas('/atlas/?year=1999&level=province', {
    catalogHook: async () => {
      catalogStarted = true;
      await catalogGate.promise;
      throw new Error('late catalog failure');
    },
  });
  const catchBoot = catchApp.api.boot();
  await waitFor(() => catalogStarted, 'Atlas catalog pending');
  catchApp.api.unmount();
  catchApp.navigateTo(route);
  const catchHistoryBefore = catchApp.historyCalls.length;
  const catchEventsBefore = catchApp.events.length;
  catalogGate.resolve();
  await catchBoot;
  await new Promise((resolve) => setTimeout(resolve, 10));
  assert.equal(catchApp.state.catalogError.value, '', 'late catalog catch must not commit catalogError');
  assert.equal(catchApp.state.featuresError.value, '');
  assert.equal(catchApp.state.features.value.length, 0);
  assert.equal(catchApp.historyCalls.length, catchHistoryBefore);
  assert.equal(catchApp.events.slice(catchEventsBefore).includes('ctamap:url-change'), false);
  assert.equal(catchApp.currentUrl(), `http://localhost${route}`);
});


test('Atlas switching to province level preserves explicit province and avoids nation-wide all request', async () => {
  const app = createAtlas('/atlas/?year=1999&level=prefecture&province=110000');
  await app.api.boot();
  await settle(app.state);
  assert.equal(app.state.province.value, '110000');
  const before = app.calls.length;
  app.api.setLevel('province');
  await settle(app.state);
  const provinceCalls = app.calls.slice(before).filter((call) => call.level === 'province' && call.year === 1999);
  assert.equal(provinceCalls.length, 1, 'level switch should issue one province-level request');
  assert.equal(provinceCalls[0].province, '110000', 'explicit Beijing must not be reset to all');
  assert.equal(app.state.level.value, 'province');
  assert.equal(app.state.province.value, '110000');
  assert.equal(app.state.featuresKey.value, '1999|province|110000');
  assert.match(app.currentUrl(), /[?&]level=province(?:&|$)/);
  assert.match(app.currentUrl(), /[?&]province=110000(?:&|$)/);
  assert.equal(app.calls.slice(before).some((call) => call.level === 'province' && call.province === 'all'), false);
});

test('Atlas province-level switch still allows explicit national overview and repairs invalid/empty province to all', async () => {
  const national = createAtlas('/atlas/?year=1999&level=prefecture&province=all');
  await national.api.boot();
  await settle(national.state);
  const beforeNational = national.calls.length;
  national.api.setLevel('province');
  await settle(national.state);
  const nationalCalls = national.calls.slice(beforeNational).filter((call) => call.level === 'province' && call.year === 1999);
  assert.equal(nationalCalls.length, 1);
  assert.equal(nationalCalls[0].province, 'all');
  assert.equal(national.state.province.value, 'all');
  assert.equal(national.state.featuresKey.value, '1999|province|all');
  assert.doesNotMatch(national.currentUrl(), /[?&]province=/);

  const invalid = createAtlas('/atlas/?year=1999&level=prefecture&province=not-a-code');
  await invalid.api.boot();
  await settle(invalid.state);
  assert.equal(invalid.state.province.value, 'all');
  const beforeInvalid = invalid.calls.length;
  invalid.api.setLevel('province');
  await settle(invalid.state);
  const invalidCalls = invalid.calls.slice(beforeInvalid).filter((call) => call.level === 'province' && call.year === 1999);
  assert.equal(invalidCalls.length, 1);
  assert.equal(invalidCalls[0].province, 'all');
  assert.equal(invalid.state.featuresKey.value, '1999|province|all');
  assert.doesNotMatch(invalid.currentUrl(), /[?&]province=/);
});


test('Atlas single-province province level exposes existing selector and explicit all/code selections remain operable', async () => {
  const source = fs.readFileSync(new URL('../src/views/Atlas.vue', import.meta.url), 'utf8');
  const templateStart = source.indexOf('<template>');
  const template = templateStart >= 0 ? source.slice(templateStart, source.lastIndexOf('</template>')) : '';
  assert.match(template, /v-if="level !== 'province' \|\| activeProvince !== 'all'"/);
  assert.match(template, /id="atlas-province"/);
  const app = createAtlas('/atlas/?year=1999&level=prefecture&province=110000');
  await app.api.boot();
  await settle(app.state);
  app.api.setLevel('province');
  await settle(app.state);
  assert.equal(app.state.level.value, 'province');
  assert.equal(app.state.province.value, '110000');

  const beforeAll = app.calls.length;
  app.api.setProvince('all');
  await settle(app.state);
  const allCalls = app.calls.slice(beforeAll).filter((call) => call.level === 'province' && call.year === 1999);
  assert.equal(allCalls.length, 1);
  assert.equal(allCalls[0].province, 'all');
  assert.equal(app.state.province.value, 'all');
  assert.equal(app.state.featuresKey.value, '1999|province|all');
  assert.doesNotMatch(app.currentUrl(), /[?&]province=/);

  const beforeCode = app.calls.length;
  app.api.setProvince('120000');
  await settle(app.state);
  const codeCalls = app.calls.slice(beforeCode).filter((call) => call.level === 'province' && call.year === 1999);
  assert.equal(codeCalls.length, 1);
  assert.equal(codeCalls[0].province, '120000');
  assert.equal(app.state.province.value, '120000');
  assert.match(app.currentUrl(), /[?&]province=120000(?:&|$)/);
});

test('perf candidate: Atlas boot combines scoped meta+counts and paints first legal geometry before catalog resolves', async () => {
  const catalogGate = makeDeferred();
  const featureGate = makeDeferred();
  let catalogStarted = false;
  let progressCalls = 0;
  let legacyMetaCalls = 0;
  const combinedMetaCalls = [];
  const app = createAtlas('/atlas/?year=1999&level=province', {
    combinedMetaHook: async (requestedYear) => {
      combinedMetaCalls.push(requestedYear);
      return {
        meta: JSON.parse(JSON.stringify(META)),
        counts: makeCounts(requestedYear),
      };
    },
    metaHook: async () => {
      legacyMetaCalls += 1;
      return JSON.parse(JSON.stringify(META));
    },
    catalogHook: async (requestedYear) => {
      catalogStarted = true;
      await catalogGate.promise;
      return {
        year: Number(requestedYear) || 1999,
        sourceYear: Number(requestedYear) || 1999,
        inherited: false,
        levels: { province: PROVINCES.map(([code, name]) => ({ code, name, count: 1, bbox: [73, 18, 135, 54] })) },
      };
    },
  });
  app.setFetchHook(async ({ record, result, onProgress }) => {
    if (record.level === 'province' && record.province === 'all') {
      onProgress({ ...result, features: result.features.slice(0, 1), catalogueOnlyIds: [] });
      progressCalls += 1;
      await featureGate.promise;
    }
    return result;
  });
  const bootPromise = app.api.boot();
  await waitFor(() => catalogStarted && app.state.features.value.length === 1, 'first legal geometry before catalog');
  assert.equal(progressCalls, 1);
  assert.equal(app.state.featuresKey.value, '', 'progressive geometry is not the final key yet');
  assert.equal(app.state.features.value.length, 1);
  assert.deepEqual(combinedMetaCalls, [1999], 'boot uses one scoped meta+counts request');
  assert.equal(legacyMetaCalls, 0, 'boot skips the separate unscoped meta request');
  assert.equal(app.countsCalls.length, 0, 'preloaded counts avoid a second scoped counts request');
  assert.equal(app.reviewCalls.length, 0, 'reviews are deferred until after first legal geometry');
  assert.equal(app.events.includes('ctamap:first-geometry'), true);

  featureGate.resolve();
  catalogGate.resolve();
  await bootPromise;
  await settle(app.state);
  assert.equal(app.state.featuresKey.value, '1999|province|all');
  assert.equal(app.state.features.value.length, 3);
  await waitFor(() => app.reviewCalls.length === 1, 'deferred reviews request');
  assert.deepEqual(app.reviewCalls, [1999]);
  await waitFor(() => app.state.nativeLevelCounts.value && app.state.nativeLevelCounts.value.year === 1999, 'preloaded counts state');
  assert.equal(app.countsCalls.length, 0);
  assert.equal(legacyMetaCalls, 0);
});

test('perf candidate: Atlas boot falls back to unscoped meta when optimistic scoped meta is rejected', async () => {
  let legacyMetaCalls = 0;
  const combinedCalls = [];
  const app = createAtlas('/atlas/?year=1999&level=province', {
    combinedMetaHook: async (requestedYear) => {
      combinedCalls.push(requestedYear);
      const error = new Error('year not in phase root');
      error.status = 404;
      error.code = 'not_found';
      throw error;
    },
    metaHook: async () => {
      legacyMetaCalls += 1;
      return JSON.parse(JSON.stringify(META));
    },
  });
  await app.api.boot();
  await settle(app.state);
  await settleCounts(app.state);
  assert.deepEqual(combinedCalls, [1999]);
  assert.equal(legacyMetaCalls, 1, 'fallback still binds the root contract through prepareNativeFeatures');
  assert.equal(app.state.featuresKey.value, '1999|province|all');
  assert.equal(app.state.features.value.length, 3);
  assert.equal(app.state.nativeLevelCounts.value.year, 1999);
});

test('perf candidate: reviews are deferred per catalog load and playback prefetch not silent duplicate', async () => {
  const app = createAtlas('/atlas/?year=1999&level=province');
  await app.api.boot();
  await settle(app.state);
  await waitFor(() => app.reviewCalls.length === 1, 'initial deferred reviews');
  assert.deepEqual(app.reviewCalls, [1999]);
  await new Promise((resolve) => setTimeout(resolve, 80));
  assert.equal(app.reviewCalls.length, 1, 'same catalog load does not repeat reviews');
});
