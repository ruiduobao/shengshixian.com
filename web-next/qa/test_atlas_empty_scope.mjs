/*
 * Atlas empty-scope state semantics regressions (synthetic fixtures only).
 * Covers:
 * - valid native FeatureCollection with 0 features (1949 Hainan) is success-empty;
 * - network failures, malformed/contract failures stay error/restricted, never empty;
 * - nationwide prefecture/county restriction stays a distinct too_large state;
 * - api.js empty response/caching and single-feature not-found semantics.
 * Run: node --test qa/test_atlas_empty_scope.mjs
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import * as atlasApi from '../src/atlas/api.js';

const ROOT = 'a'.repeat(64);
const PROVINCES = [
  ['110000', '合成省-110000'],
  ['120000', '合成省-120000'],
];
const FULL_META = {
  ok: true,
  rootVersion: ROOT,
  scope: 'full-1949-2026',
  fullCoverage: true,
  partial: false,
  previewOnly: false,
  coverage: null,
  overlay: null,
};

function nativeResult(record, { features = [], ...overrides } = {}) {
  return {
    year: Number(record.year),
    level: String(record.level),
    province: String(record.province),
    features,
    precision: 'native',
    reviewedOverlay: null,
    catalogueOnlyIds: [],
    warnings: [],
    historicalReference: false,
    precisionNote: '',
    rejected: false,
    rootVersion: ROOT,
    scope: FULL_META.scope,
    fullCoverage: true,
    partial: false,
    previewOnly: false,
    coverage: null,
    overlay: null,
    empty: features.length === 0,
    ...overrides,
  };
}

function makeCounts(year) {
  return {
    ok: true,
    year: Number(year),
    rootVersion: ROOT,
    province: 0,
    prefecture: 0,
    county: 0,
    total: 0,
    catalogueOnly: { province: 0, prefecture: 0, county: 0, total: 0 },
    scope000000: { province: 0, prefecture: 0, county: 0, total: 0 },
  };
}

async function settle(state) {
  for (let i = 0; i < 200; i += 1) {
    await new Promise((resolve) => setTimeout(resolve, 0));
    if (!state.featuresLoading.value) return;
  }
  throw new Error('Atlas simulation did not settle');
}

function createAtlas(initialUrl, { fetchHook = null, years = [1949, 1999] } = {}) {
  const source = fs.readFileSync(new URL('../src/views/Atlas.vue', import.meta.url), 'utf8');
  const scriptMatch = source.match(/<script setup>([\s\S]*?)<\/script>/);
  if (!scriptMatch) throw new Error('Atlas.vue missing script setup');
  const script = scriptMatch[1].replace(/^import[\s\S]*?from\s+['"][^'"]+['"];?[ \t]*$/gm, '');
  const u = new URL(initialUrl, 'http://localhost');
  const loc = { pathname: u.pathname, search: u.search };
  const location = {
    get pathname() { return loc.pathname; },
    get search() { return loc.search; },
    get origin() { return 'http://localhost'; },
    get href() { return `http://localhost${loc.pathname}${loc.search}`; },
  };
  const windowMock = {
    location,
    history: {
      state: null,
      replaceState(state, _title, next) {
        this.state = state;
        const n = new URL(next, 'http://localhost');
        loc.pathname = n.pathname;
        loc.search = n.search;
      },
    },
    addEventListener() {},
    removeEventListener() {},
    dispatchEvent() { return true; },
  };
  const calls = [];
  const lifecycle = { mounted: [], unmounted: [] };
  const ref = (value) => ({ value });
  const computed = (fn) => ({ get value() { return fn(); } });
  const host = {
    ref,
    computed,
    watch: () => {},
    nextTick: () => Promise.resolve(),
    onMounted: (fn) => lifecycle.mounted.push(fn),
    onBeforeUnmount: (fn) => lifecycle.unmounted.push(fn),
    window: windowMock,
    URL,
    URLSearchParams,
    AbortController,
    CustomEvent: class CustomEvent { constructor(type, init) { this.type = type; this.detail = init?.detail; } },
    setTimeout,
    clearTimeout,
    console,
    FALLBACK_YEARS: years,
    fetchCatalog: async (requestedYear) => ({
      year: Number(requestedYear) || 1949,
      sourceYear: Number(requestedYear) || 1949,
      inherited: false,
      levels: {
        province: PROVINCES.map(([code, name]) => ({
          code,
          name,
          count: 1,
          bbox: [73, 18, 135, 54],
        })),
      },
    }),
    fetchReviews: async () => [],
    fetchYears: async () => years.slice(),
    fetchNativeLevelCounts: async (requestedYear) => makeCounts(requestedYear),
    prepareNativeFeatures: async () => JSON.parse(JSON.stringify(FULL_META)),
    isAbortError: (error) => Boolean(error && (error.aborted || error.name === 'AbortError')),
    nativeAvailableYears: () => years.slice(),
    nativeAllowsCompleteScopeAll: (meta) => Boolean(meta && meta.fullCoverage === true),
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
    geometryGate: () => false,
    isGeometryProposal: () => false,
    looksLikeGeometry: () => false,
    proposalFeatureId: () => '',
    fetchNativeFeatures: async (params = {}) => {
      const record = {
        year: Number(params.year),
        level: String(params.level),
        province: String(params.province),
        featureId: params.featureId == null ? '' : String(params.featureId),
      };
      calls.push(record);
      if (typeof fetchHook === 'function') return await fetchHook({ record, params, defaultResult: nativeResult(record) });
      return nativeResult(record);
    },
  };
  host.__lifecycle = lifecycle;
  const context = vm.createContext(host);
  const expose = `\n;globalThis.__atlas = {
    boot, loadFeatures, retry, setYear, setLevel, setProvince,
    unmount: () => { for (const fn of __lifecycle.unmounted) fn() },
    state: {
      year, level, province, features, featuresKey, featuresLoading, precision,
      precisionMessage, precisionPartialKind, nativeContract,
      nativeContractStateName, featuresError, catalogError,
    },
    helpers: {
      emptyState: () => emptyState.value,
      precisionInfo: () => precisionInfo.value,
    },
  };`;
  vm.runInContext(script + expose, context, { filename: 'Atlas.vue#script-setup' });
  return {
    api: context.__atlas,
    state: context.__atlas.state,
    helpers: context.__atlas.helpers,
    calls,
  };
}

test('Atlas API: valid native 0-feature scope succeeds; network/contract failures still reject', async () => {
  const previousFetch = globalThis.fetch;
  try {
    const rootEmpty = '1'.repeat(64);
    const emptyBody = {
      type: 'FeatureCollection',
      year: 1949,
      level: 'province',
      province: '460000',
      precision: 'native',
      features: [],
      catalogueOnlyIds: [],
      rootVersion: rootEmpty,
      scope: 'full-1949-2026',
      fullCoverage: true,
      partial: false,
      previewOnly: false,
      coverage: null,
      overlay: null,
    };
    globalThis.fetch = async () => new Response(JSON.stringify(emptyBody), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });
    const result = await atlasApi.fetchNativeFeatures({
      year: 1949,
      level: 'province',
      province: '460000',
      rootVersion: rootEmpty,
    });
    assert.equal(result.features.length, 0);
    assert.equal(result.precision, 'native');
    assert.equal(result.empty, true);
    assert.equal(result.rootVersion, rootEmpty);
    assert.equal(result.rejected, false);

    // Single-feature lookup with 0 features remains an explicit not-found rejection.
    const rootMissingFeature = '2'.repeat(64);
    globalThis.fetch = async () => new Response(JSON.stringify({
      ...emptyBody,
      rootVersion: rootMissingFeature,
      featureId: 'prov-missing',
    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    await assert.rejects(
      () => atlasApi.fetchNativeFeatures({
        year: 1949,
        level: 'province',
        province: '460000',
        featureId: 'prov-missing',
        rootVersion: rootMissingFeature,
      }),
      /未找到请求的原始精度要素/,
    );

    // Top-level contract echo mismatch is a validation failure, not empty success.
    const rootScopeMismatch = '3'.repeat(64);
    globalThis.fetch = async () => new Response(JSON.stringify({
      ...emptyBody,
      province: '110000',
      rootVersion: rootScopeMismatch,
    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    await assert.rejects(
      () => atlasApi.fetchNativeFeatures({
        year: 1949,
        level: 'province',
        province: '460000',
        rootVersion: rootScopeMismatch,
      }),
      /顶层范围与请求不一致/,
    );

    // Stale/mismatched rootVersion is a contract failure.
    const rootRequested = '4'.repeat(64);
    const rootResponse = '5'.repeat(64);
    globalThis.fetch = async () => new Response(JSON.stringify({
      ...emptyBody,
      rootVersion: rootResponse,
    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    await assert.rejects(
      () => atlasApi.fetchNativeFeatures({
        year: 1949,
        level: 'province',
        province: '460000',
        rootVersion: rootRequested,
      }),
      (error) => error && error.code === 'stale_root_version',
    );

    // Network failure remains an ApiError, never an empty result.
    const rootNetwork = '6'.repeat(64);
    globalThis.fetch = async () => { throw new TypeError('network down'); };
    await assert.rejects(
      () => atlasApi.fetchNativeFeatures({
        year: 1949,
        level: 'province',
        province: '460000',
        rootVersion: rootNetwork,
      }),
      /无法连接数据服务/,
    );

    // HTTP error remains an ApiError with status/code, never an empty result.
    const rootHttp = '7'.repeat(64);
    globalThis.fetch = async () => new Response(JSON.stringify({
      error: '原生要素数据暂不可用',
      code: 'unavailable',
      precision: 'native',
    }), { status: 503, headers: { 'Content-Type': 'application/json' } });
    await assert.rejects(
      () => atlasApi.fetchNativeFeatures({
        year: 1949,
        level: 'province',
        province: '460000',
        rootVersion: rootHttp,
      }),
      (error) => error && error.status === 503 && error.code === 'unavailable',
    );
  } finally {
    globalThis.fetch = previousFetch;
  }
});

test('Atlas 1949 Hainan: valid 0-feature province scope is success empty, not load failure', async () => {
  const app = createAtlas('/atlas/?year=1949&level=province&province=460000');
  await app.api.boot();
  await settle(app.state);
  const empty = app.helpers.emptyState();
  assert.equal(app.state.features.value.length, 0);
  assert.equal(app.state.featuresError.value, '');
  assert.equal(app.state.precision.value, 'native');
  assert.equal(app.state.precisionMessage.value, '');
  assert.equal(empty.kind, 'empty');
  assert.equal(empty.canRetry, false);
  assert.equal(empty.title, '1949 年暂无省级数据');
  assert.equal(empty.text, '可切换年份查看。');
  assert.equal(app.calls.some((call) => call.year === 1949 && call.level === 'province' && call.province === '460000'), true);
  app.api.unmount();
});

test('Atlas 1949 Hainan: valid 0-feature county scope is success empty with explicit 0-unit copy', async () => {
  const app = createAtlas('/atlas/?year=1949&level=county&province=460000');
  await app.api.boot();
  await settle(app.state);
  const empty = app.helpers.emptyState();
  assert.equal(app.state.features.value.length, 0);
  assert.equal(app.state.featuresError.value, '');
  assert.equal(app.state.precision.value, 'native');
  assert.equal(empty.kind, 'empty');
  assert.equal(empty.canRetry, false);
  assert.equal(empty.title, '1949 年暂无县级数据');
  assert.match(empty.text, /海南省（460000）该年为 0 个单元/);
  assert.equal(app.calls.some((call) => call.year === 1949 && call.level === 'county' && call.province === '460000'), true);
  assert.equal(app.calls.some((call) => call.level === 'county' && call.province === 'all'), false);
  app.api.unmount();
});

test('Atlas 1949 Hainan: network failure and contract failures stay distinct from empty success', async () => {
  const network = createAtlas('/atlas/?year=1949&level=province&province=460000', {
    fetchHook: async () => {
      throw new Error('无法连接数据服务，请稍后重试');
    },
  });
  await network.api.boot();
  await settle(network.state);
  const networkEmpty = network.helpers.emptyState();
  assert.equal(network.state.features.value.length, 0);
  assert.match(network.state.featuresError.value, /无法连接数据服务/);
  assert.equal(network.state.precision.value, 'unavailable');
  assert.equal(networkEmpty.kind, 'error');
  assert.equal(networkEmpty.canRetry, true);
  assert.equal(network.state.precisionMessage.value, '请重试，底图与十段线仍可查看');
  network.api.unmount();

  const badContract = createAtlas('/atlas/?year=1949&level=province&province=460000', {
    fetchHook: async ({ record, defaultResult }) => ({
      ...defaultResult,
      rootVersion: '',
      fullCoverage: null,
    }),
  });
  await badContract.api.boot();
  await settle(badContract.state);
  const badContractEmpty = badContract.helpers.emptyState();
  assert.equal(badContract.state.features.value.length, 0);
  assert.equal(badContract.state.precision.value, 'unavailable');
  assert.equal(badContractEmpty.kind, 'error');
  assert.equal(badContractEmpty.canRetry, true);
  badContract.api.unmount();

  const partialContract = createAtlas('/atlas/?year=1949&level=province&province=460000', {
    fetchHook: async () => {
      const error = new Error('当前根仅声明有限局部覆盖，province=all 不宣称全国，已拒绝');
      error.status = 409;
      error.code = 'partial_coverage_nationwide_unavailable';
      throw error;
    },
  });
  await partialContract.api.boot();
  await settle(partialContract.state);
  const partialEmpty = partialContract.helpers.emptyState();
  assert.equal(partialContract.state.features.value.length, 0);
  assert.equal(partialEmpty.kind, 'restricted');
  assert.notEqual(partialEmpty.kind, 'empty');
  assert.equal(partialEmpty.canRetry, false);
  partialContract.api.unmount();
});

test('Atlas nationwide prefecture/county restriction is too_large, distinct from empty and error', async () => {
  for (const level of ['prefecture', 'county']) {
    const app = createAtlas(`/atlas/?year=1949&level=${level}&province=all`);
    await app.api.boot();
    await settle(app.state);
    const empty = app.helpers.emptyState();
    const precision = app.helpers.precisionInfo();
    assert.equal(app.state.features.value.length, 0);
    assert.equal(app.state.featuresError.value, '');
    assert.equal(app.state.precision.value, 'unavailable');
    assert.equal(precision.key, 'too_large');
    assert.equal(precision.label, '范围过大');
    assert.equal(empty.kind, 'too_large');
    assert.equal(empty.kind === 'empty', false);
    assert.equal(empty.canRetry, false);
    assert.match(empty.text, /全国地级\/县级原始精度范围过大/);
    assert.match(empty.text, /请选择省份或放大到可见省后查看/);
    assert.equal(app.calls.length, 0, 'nationwide dense restriction must not issue a nation-wide native request');
    app.api.unmount();
  }
});
