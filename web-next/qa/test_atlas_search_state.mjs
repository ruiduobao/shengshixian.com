/*
 * Atlas sidebar search state regressions (synthetic fixtures only).
 * Covers loading vs 503 error/retry vs empty-result distinction while keeping
 * the existing debounce/abort/request-token flow.
 * Run: node --test qa/test_atlas_search_state.mjs
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import { ref, computed, watch, nextTick } from 'vue';
import { isDisplayOnlyPrefecture } from '../src/atlas/displayCarriers.js';

const ROOT = 'a'.repeat(64);
const META = {
  ok: true, rootVersion: ROOT, scope: 'native-1999-preview',
  fullCoverage: false, partial: true, previewOnly: false,
  coverage: {
    mode: 'phase', years: [1999], levels: ['province', 'prefecture', 'county'],
    provinces: ['110000', '120000', '130000'],
    scopeIds: ['1999/province/all'],
    completeScopeIds: ['1999/province/all'],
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

function makeCounts(year = 1999) {
  return {
    ok: true, year: Number(year), rootVersion: ROOT,
    province: 3, prefecture: 0, county: 0, total: 3,
    catalogueOnly: { province: 0, prefecture: 0, county: 0, total: 0 },
    scope000000: { province: 0, prefecture: 0, county: 0, total: 0 },
  };
}
function makeCountsPayload(year = 1999) {
  const c = makeCounts(year);
  return {
    ok: true, year: c.year, rootVersion: c.rootVersion,
    levelCounts: { year: c.year, province: c.province, prefecture: c.prefecture, county: c.county, total: c.total },
    catalogueOnly: c.catalogueOnly, scope000000: c.scope000000,
  };
}

async function waitFor(predicate, label = 'condition', timeoutMs = 2000) {
  const deadline = Date.now() + timeoutMs;
  while (!predicate()) {
    if (Date.now() > deadline) throw new Error(`Timed out waiting for ${label}`);
    await new Promise((resolve) => setTimeout(resolve, 2));
  }
}

function createSearchAtlas(initialUrl = '/atlas/?year=1999&level=province') {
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
  const windowMock = {
    location,
    history: { state: null, replaceState(state, _title, next) { this.state = state; const n = new URL(next, 'http://localhost'); loc.pathname = n.pathname; loc.search = n.search; } },
    addEventListener() {}, removeEventListener() {}, dispatchEvent() { return true; },
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
    scrollTo() {}, pageYOffset: 0, innerWidth: 1440, innerHeight: 900,
  };
  const lifecycle = { mounted: [], unmounted: [] };
  const searchCalls = [];
  let searchHandler = async () => ({ ok: true, status: 200, async json() { return { results: [] }; } });
  const host = {
    ref, computed, watch, nextTick,
    onMounted: (fn) => lifecycle.mounted.push(fn),
    onBeforeUnmount: (fn) => lifecycle.unmounted.push(fn),
    window: windowMock, URL, URLSearchParams, AbortController,
    CustomEvent: class CustomEvent { constructor(type, init) { this.type = type; this.detail = init?.detail; } },
    setTimeout, clearTimeout, console,
    isDisplayOnlyPrefecture,
    FALLBACK_YEARS: [1999],
    fetch: async (url, init = {}) => {
      const parsed = new URL(String(url), 'http://localhost');
      searchCalls.push({ url: parsed.pathname + parsed.search, signal: init.signal });
      return await searchHandler(url, init);
    },
    fetchCatalog: async (requestedYear) => ({
      year: Number(requestedYear) || 1999, sourceYear: Number(requestedYear) || 1999, inherited: false,
      levels: { province: PROVINCES.map(([code, name]) => ({ code, name, count: 1, bbox: [73, 18, 135, 54] })) },
    }),
    fetchReviews: async () => [],
    fetchYears: async () => [1999],
    fetchNativeLevelCounts: async (requestedYear) => makeCountsPayload(requestedYear),
    prepareNativeFeatures: async () => JSON.parse(JSON.stringify(META)),
    isAbortError: (error) => Boolean(error && (error.aborted || error.name === 'AbortError')),
    nativeAvailableYears: () => [1999],
    nativeAllowsCompleteScopeAll: () => true,
    qualityNotices: () => [],
    normalizeDrillLevel: (value) => {
      const v = String(value || '').toLowerCase();
      return v === 'province' || v === 'prefecture' || v === 'county' ? v : '';
    },
    nextDrillLevel: (value) => value === 'province' ? 'prefecture' : value === 'prefecture' ? 'county' : '',
    drillLevelLabel: (value) => value === 'province' ? '省级' : value === 'prefecture' ? '地级' : '县级',
    drillReturnTarget: () => null,
    resolveDrillFeatures: (list) => ({ features: Array.isArray(list) ? list : [], binding: 'none', notice: '', frameFeature: null }),
    createParentRelationLoader: () => ({ load: async () => null, clearCache() {} }),
    PUBLIC_FEATURE_FIELDS: [],
    PUBLIC_FEATURE_LABELS: {},
    formatPublicValue: (value) => String(value == null ? '' : value),
    pickPublicProperties: (properties) => properties || {},
    buildScene: () => ({ bbox: null }),
    project: () => [0, 0],
    geometryGate: () => false, isGeometryProposal: () => false, looksLikeGeometry: () => false, proposalFeatureId: () => '',
    fetchNativeFeatures: async (params = {}) => {
      const { year, level, province, featureId } = params;
      const record = { year: Number(year), level: String(level), province: String(province), featureId: featureId == null ? '' : String(featureId) };
      const features = level === 'province'
        ? (province === 'all' ? ALL_FEATURES.slice() : ALL_FEATURES.filter((f) => f.code === province || f.provinceCode === province))
        : [];
      return {
        year: record.year, level: record.level, province: record.province, features,
        precision: 'native', reviewedOverlay: null, catalogueOnlyIds: [], warnings: [],
        historicalReference: false, precisionNote: '', rejected: false, rootVersion: ROOT,
        scope: META.scope, fullCoverage: false, partial: true, previewOnly: false,
        coverage: JSON.parse(JSON.stringify(META.coverage)), overlay: null,
      };
    },
  };
  const context = vm.createContext(host);
  const expose = `\n;globalThis.__atlas = {
    boot, loadFeatures,
    state: { year, level, province, featureId, features, featuresKey, featuresLoading,
      searchQuery, searchOpen, searchActive, searchRemoteResults, searchRemoteQuery,
      searchRemoteYear, searchRemoteLoading,
      searchRemoteError: typeof searchRemoteError === 'undefined' ? { value: '' } : searchRemoteError,
      searchRemoteErrorVisible: typeof searchRemoteErrorVisible === 'undefined' ? { value: false } : searchRemoteErrorVisible,
      searchPending: typeof searchPending === 'undefined' ? { value: false } : searchPending,
      searchRemoteRetry: typeof searchRemoteRetry === 'undefined' ? { value: 0 } : searchRemoteRetry,
      searchResults },
    actions: { onSearchInput, retrySearch: typeof retrySearch === 'function' ? retrySearch : () => {} },
    unmount: () => { for (const fn of __lifecycle.unmounted) fn() },
  };`;
  vm.runInContext(script + expose, context, { filename: 'Atlas.vue#script-setup' });
  return {
    source,
    api: context.__atlas,
    state: context.__atlas.state,
    searchCalls,
    setSearchHandler(fn) { searchHandler = fn; },
    unmount() { for (const fn of lifecycle.unmounted) fn(); },
  };
}

async function settleAtlas(app) {
  await app.api.boot();
  await waitFor(() => !app.state.featuresLoading.value, 'Atlas features settle');
}

function response(status, body) {
  return {
    ok: status >= 200 && status < 300,
    status,
    async json() { return body; },
  };
}

function searchViewFor(state) {
  if (state.searchPending.value) return 'loading';
  if (state.searchRemoteErrorVisible.value) return 'error';
  if (!state.searchResults.value.length) return 'empty';
  return 'results';
}

test('Atlas sidebar search: pending loading, 503 visible error with retry, and empty result stay distinct', async () => {
  const app = createSearchAtlas();
  const templateStart = app.source.indexOf('<template>');
  const templateEnd = app.source.lastIndexOf('</template>');
  const template = templateStart >= 0 && templateEnd > templateStart
    ? app.source.slice(templateStart + '<template>'.length, templateEnd) : '';
  assert.ok(template.includes('加载中…'));
  assert.ok(template.includes('无匹配结果'));
  await settleAtlas(app);
  app.state.searchOpen.value = true;

  // 1) Loading: the remote request is still pending; do not claim "no match".
  let releasePending;
  const pending = new Promise((resolve) => { releasePending = resolve; });
  app.setSearchHandler(async () => pending);
  app.state.searchQuery.value = '查无此地';
  app.api.actions.onSearchInput();
  await waitFor(() => app.state.searchRemoteLoading.value, 'search pending state');
  await waitFor(() => app.searchCalls.length === 1, 'search request started');
  assert.equal(searchViewFor(app.state), 'loading');
  assert.equal(app.state.searchRemoteErrorVisible.value, false);
  assert.equal(app.state.searchResults.value.length, 0);
  assert.equal(app.searchCalls[0].url, '/api/search?year=1999&q=%E6%9F%A5%E6%97%A0%E6%AD%A4%E5%9C%B0');

  // 2) Empty result after settlement is explicitly distinct from loading.
  releasePending(response(200, { results: [] }));
  await waitFor(() => !app.state.searchRemoteLoading.value, 'empty search settle');
  assert.equal(searchViewFor(app.state), 'empty');
  assert.equal(app.state.searchPending.value, false);
  assert.equal(app.state.searchRemoteErrorVisible.value, false);

  // 3) 503 shows a visible retryable error, never "no match".
  app.setSearchHandler(async () => response(503, { error: '目录暂不可用' }));
  app.state.searchQuery.value = '服务失败测试';
  app.api.actions.onSearchInput();
  await waitFor(() => app.state.searchRemoteErrorVisible.value, '503 visible error');
  assert.equal(searchViewFor(app.state), 'error');
  assert.equal(app.state.searchPending.value, false);
  assert.match(app.state.searchRemoteError.value, /暂不可用|稍后重试/);

  // 4) Retry clears the error into loading, then settles into empty again.
  let releaseRetry;
  const retryPending = new Promise((resolve) => { releaseRetry = resolve; });
  app.setSearchHandler(async () => retryPending);
  app.api.actions.retrySearch();
  await waitFor(() => app.state.searchRemoteLoading.value && !app.state.searchRemoteErrorVisible.value, 'retry loading');
  await waitFor(() => app.searchCalls.length === 3, 'retry request started');
  assert.equal(searchViewFor(app.state), 'loading');
  assert.equal(app.searchCalls.length, 3);
  releaseRetry(response(200, { results: [] }));
  await waitFor(() => !app.state.searchRemoteLoading.value, 'retry settle');
  assert.equal(searchViewFor(app.state), 'empty');
  assert.equal(app.state.searchRemoteErrorVisible.value, false);
  app.unmount();
});
