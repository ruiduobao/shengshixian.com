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
import { fileURLToPath } from 'node:url';
import { requestNativeImmutable } from '../src/atlas/immutable-fullscope-cache.js';
import * as atlasApi from '../src/atlas/api.js';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const encoder = new TextEncoder();
const sha = (s) => createHash('sha256').update(s).digest('hex');
const ROOT = 'a'.repeat(64);
const ROOT2 = 'b'.repeat(64);
const revOf = (root) => `${root}.${'c'.repeat(64)}.${'d'.repeat(64)}.${'e'.repeat(64)}.1999.province.all.rev:0`;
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

function createAtlas(initialUrl, { allowYear2000 = false } = {}) {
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
  const windowMock = {
    location,
    history: { get state() { return historyState; }, replaceState(s, _t, url) { historyState = s; const n = new URL(url, 'http://localhost'); loc.pathname = n.pathname; loc.search = n.search; } },
    addEventListener() {}, removeEventListener() {}, dispatchEvent() { return true; }, setTimeout, clearTimeout,
  };
  const calls = [];
  let fetchHook = null;
  const ref = (value) => ({ value });
  const computed = (fn) => ({ get value() { return fn(); } });
  const host = {
    ref, computed, watch: () => {}, nextTick: () => Promise.resolve(), onMounted: () => {}, onBeforeUnmount: () => {},
    window: windowMock, URL, URLSearchParams, AbortController,
    CustomEvent: class CustomEvent { constructor(type, init) { this.type = type; this.detail = init?.detail; } },
    setTimeout, clearTimeout, console,
    FALLBACK_YEARS: [1999, 2000],
    fetchCatalog: async (requestedYear) => ({
      year: Number(requestedYear) || 1999, sourceYear: Number(requestedYear) || 1999, inherited: false,
      levels: { province: PROVINCES.map(([code, name]) => ({ code, name, count: 1, bbox: [73, 18, 135, 54] })) },
    }),
    fetchReviews: async () => [],
    fetchYears: async () => [1999, 2000],
    prepareNativeFeatures: async () => JSON.parse(JSON.stringify(META)),
    isAbortError: (error) => Boolean(error && (error.aborted || error.name === 'AbortError')),
    nativeAvailableYears: (meta) => (meta && meta.coverage && Array.isArray(meta.coverage.years) ? meta.coverage.years : [1999, 2000]),
    nativeAllowsCompleteScopeAll: (meta, year, level, province = 'all') => {
      if (!meta || meta.fullCoverage === true) return true;
      if (meta.partial !== true || String(province) !== 'all' || String(level) !== 'province') return false;
      const complete = Array.isArray(meta.coverage?.completeScopeIds) ? meta.coverage.completeScopeIds : [];
      return Number.isInteger(Number(year)) && complete.includes(`${Number(year)}/${level}/all`);
    },
    qualityNotices: () => [],
    buildScene: () => ({ bbox: null }),
    project: () => [0, 0],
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
  const context = vm.createContext(host);
  const expose = `\n;globalThis.__atlas = {
    boot, loadFeatures, selectSearchResult, selectFeature, setLevel, setProvince, setYear, resetNativeState, retry,
    state: { year, level, province, lastProvince, featureId, features, featuresKey, featuresLoading, precision,
      precisionMessage, nativeContract, nativeContractStateName, featuresError, catalogueOnlyIds, showCatalogueReference },
    helpers: {
      sceneFeatures: () => sceneFeatures.value,
      catalogueOnlyIds: () => [...catalogueOnlyIds.value],
    }
  };`;
  vm.runInContext(script + expose, context, { filename: 'Atlas.vue#script-setup' });
  return {
    api: context.__atlas, state: context.__atlas.state,
    setFetchHook(fn) { fetchHook = fn; },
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
