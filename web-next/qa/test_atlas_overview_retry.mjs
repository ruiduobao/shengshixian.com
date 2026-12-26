/*
 * Atlas overview -> native upgrade failure/retry regression.
 * When a zoom-triggered native upgrade fails while an overview frame is on
 * screen, Atlas must show an explicit failure state with a retry entry (never
 * stay on "已放大，正在加载原始精度…"), keep the overview frame, and the retry
 * must re-run the same native load (recovering to native precision).
 * Synthetic fixtures only; no network/browser/build.
 * Run: node --test qa/test_atlas_overview_retry.mjs
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const ROOT = 'a'.repeat(64);
const ATLAS_SOURCE = fs.readFileSync(new URL('../src/views/Atlas.vue', import.meta.url), 'utf8');
const TEMPLATE = ATLAS_SOURCE.slice(ATLAS_SOURCE.indexOf('<template>'), ATLAS_SOURCE.lastIndexOf('</template>'));

function overviewResult(year, level) {
  // Atlas normalizes native/overview features to a flat shape (featureId and
  // properties at the top level), matching src/atlas/api.js output.
  const features = [
    {
      featureId: 'p-110000', code: '110000', name: '合成省 A', level, provinceCode: '110000',
      provinceName: '合成省 A', year, kind: '省',
      geometry: { type: 'Polygon', coordinates: [[[115, 39], [117, 39], [117, 41], [115, 41], [115, 39]]] },
    },
    {
      featureId: 'p-120000', code: '120000', name: '合成省 B', level, provinceCode: '120000',
      provinceName: '合成省 B', year, kind: '省',
      geometry: { type: 'Polygon', coordinates: [[[117, 39], [119, 39], [119, 41], [117, 41], [117, 39]]] },
    },
  ];
  return { kind: 'overview', year, level, province: 'all', features, precision: 'overview', featureCount: features.length };
}

function nativeResult(year, level, province) {
  // Same units as the overview frame, now at native precision, so the retry
  // recovery path replaces the overview geometries rather than keeping them.
  const base = overviewResult(Number(year), String(level));
  const features = base.features.map((feature, index) => ({
    ...feature,
    native: true,
    featureId: index === 0 ? 'p-110000' : 'p-120000',
  }));
  return {
    year: Number(year), level: String(level), province: String(province),
    precision: 'native', features, reviewedOverlay: null,
    catalogueOnlyIds: [], warnings: [], rootVersion: ROOT, fullCoverage: true, partial: false,
    previewOnly: false, coverage: null, overlay: null, empty: false,
  };
}

async function settle(state) {
  for (let i = 0; i < 300; i += 1) {
    await new Promise((resolve) => setTimeout(resolve, 0));
    if (!state.featuresLoading.value && !(state.supplementLoading && state.supplementLoading.value)) return;
  }
  throw new Error('Atlas simulation did not settle');
}

// `upgradeAttempts` counts native upgrade requests; the first `failCount`
// attempts throw, later attempts succeed (retry recovery).
function createAtlas({ failCount = 1 } = {}) {
  const script = (ATLAS_SOURCE.match(/<script setup>([\s\S]*?)<\/script>/) || [])[1]
    ?.replace(/^import[\s\S]*?from\s+['"][^'"]+['"];?[ \t]*$/gm, '');
  if (!script) throw new Error('Atlas.vue missing script setup');
  const u = new URL('/atlas/?year=1999&level=province&province=all', 'http://localhost');
  const loc = { pathname: u.pathname, search: u.search };
  const location = {
    get pathname() { return loc.pathname; },
    get search() { return loc.search; },
    get origin() { return 'http://localhost'; },
    get href() { return `http://localhost${loc.pathname}${loc.search}`; },
  };
  const windowMock = {
    location,
    history: { state: null, replaceState(state, _t, next) { const n = new URL(next, 'http://localhost'); loc.pathname = n.pathname; loc.search = n.search; } },
    addEventListener() {},
    removeEventListener() {},
    dispatchEvent() { return true; },
  };
  const ref = (value) => ({ value });
  const computed = (fn) => ({ get value() { return fn(); } });
  const lifecycle = { mounted: [], unmounted: [] };
  const nativeCalls = [];
  const host = {
    ref, computed, watch: () => {}, nextTick: () => Promise.resolve(),
    onMounted: (fn) => lifecycle.mounted.push(fn),
    onBeforeUnmount: (fn) => lifecycle.unmounted.push(fn),
    window: windowMock, URL, URLSearchParams, AbortController,
    CustomEvent: class CustomEvent { constructor(type, init) { this.type = type; this.detail = init?.detail; } },
    setTimeout, clearTimeout, console,
    FALLBACK_YEARS: [1999, 2000],
    fetchCatalog: async (requestedYear) => ({
      year: Number(requestedYear) || 1999, sourceYear: Number(requestedYear) || 1999, inherited: false,
      levels: { province: [{ code: '110000', name: '合成省 A', count: 1, bbox: [73, 18, 135, 54] }] },
    }),
    fetchReviews: async () => [],
    fetchYears: async () => [1999, 2000],
    fetchNativeLevelCounts: async (requestedYear) => ({
      ok: true, year: Number(requestedYear), rootVersion: ROOT,
      province: 0, prefecture: 0, county: 0, total: 0,
      catalogueOnly: { province: 0, prefecture: 0, county: 0, total: 0 },
      scope000000: { province: 0, prefecture: 0, county: 0, total: 0 },
    }),
    prepareNativeFeatures: async () => ({ ok: true, rootVersion: ROOT, scope: 'full-1999-2026', fullCoverage: true, partial: false, previewOnly: false, coverage: null, overlay: null }),
    fetchOverview: async (year, level) => overviewResult(Number(year), String(level)),
    fetchOverviewIndex: async () => ({ years: [1999, 2000], coverage: {}, files: { '1999/province': {} }, has: (year, level) => Number(year) === 1999 && String(level) === 'province' }),
    fetchNativeFeatures: async (params = {}) => {
      nativeCalls.push(params);
      if (nativeCalls.length <= failCount) {
        const error = new Error('原始精度服务暂不可用');
        error.status = 503;
        throw error;
      }
      return nativeResult(Number(params.year), String(params.level), String(params.province));
    },
    isAbortError: (error) => Boolean(error && (error.aborted || error.name === 'AbortError')),
    nativeAvailableYears: () => [1999, 2000],
    nativeAllowsCompleteScopeAll: (meta) => Boolean(meta && meta.fullCoverage === true),
    qualityNotices: () => [],
    normalizeDrillLevel: (value) => (['province', 'prefecture', 'county'].includes(String(value || '')) ? String(value) : ''),
    nextDrillLevel: (value) => (value === 'province' ? 'prefecture' : value === 'prefecture' ? 'county' : ''),
    drillLevelLabel: (value) => (value === 'province' ? '省级' : value === 'prefecture' ? '地级' : '县级'),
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
  };
  host.__lifecycle = lifecycle;
  const context = vm.createContext(host);
  const expose = `\n;globalThis.__atlas = {
    boot, onViewportChange, maybeUpgradeNative, retryOverviewUpgrade,
    unmount: () => { for (const fn of __lifecycle.unmounted) fn() },
    state: {
      year, level, province, features, featuresKey, featuresLoading, supplementLoading, precision,
      precisionMessage, overviewMeta, overviewUpgradeFailed, nativeContractStateName,
    },
    helpers: { precisionInfo: () => precisionInfo.value },
  };`;
  vm.runInContext(script + expose, context, { filename: 'Atlas.vue#script-setup' });
  return { api: context.__atlas, state: context.__atlas.state, helpers: context.__atlas.helpers, nativeCalls };
}

test('overview frame stays; failed native upgrade shows explicit retry state and recovers on retry', async () => {
  const app = createAtlas({ failCount: 1 });
  await app.api.boot();
  await settle(app.state);
  assert.equal(app.state.precision.value, 'overview');
  assert.equal(app.state.features.value.length, 2, 'overview frame drawn');
  assert.equal(app.state.overviewUpgradeFailed.value, false);
  assert.equal(app.helpers.precisionInfo().key, 'overview');
  assert.match(app.helpers.precisionInfo().note, /降低精度显示|加载原始精度/);

  // Zoom in: onViewportChange fires the viewport upgrade, whose native request
  // fails. The overview frame must remain, and the state must switch from the
  // perpetual "loading" copy to an explicit failure + retry entry.
  app.api.onViewportChange({ bbox: [115, 39, 117, 41], zoom: 2 });
  await settle(app.state);
  assert.equal(app.nativeCalls.length, 1, 'one upgrade request was issued');
  assert.equal(app.state.precision.value, 'overview', 'overview frame retained after failure');
  assert.equal(app.state.features.value.length, 2, 'overview geometry not cleared');
  assert.equal(app.state.overviewUpgradeFailed.value, true);
  const info = app.helpers.precisionInfo();
  assert.equal(info.key, 'overview_failed');
  assert.equal(info.label, '概览');
  assert.match(info.note, /原始精度暂时未能加载/);
  assert.match(info.note, /重试/);
  assert.doesNotMatch(info.note, /正在加载原始精度/, 'no perpetual loading note after failure');

  // Retry re-runs the same native load and recovers to native precision.
  app.api.retryOverviewUpgrade();
  await settle(app.state);
  assert.equal(app.nativeCalls.length, 2, 'retry issued a second native request');
  assert.equal(app.state.precision.value, 'native');
  assert.equal(app.state.overviewUpgradeFailed.value, false);
  assert.equal(app.state.overviewMeta.value, null, 'overview meta cleared once native committed');
  assert.equal(app.helpers.precisionInfo().key, 'native');
  app.api.unmount();
});

test('collapsing the viewport clears the stale failure state instead of triggering a load', async () => {
  const app = createAtlas({ failCount: 1 });
  await app.api.boot();
  await settle(app.state);
  app.api.onViewportChange({ bbox: [115, 39, 117, 41], zoom: 2 });
  await settle(app.state);
  assert.equal(app.state.overviewUpgradeFailed.value, true);
  // Zoom back out to the full nationwide viewport, then click retry: no new
  // native request; the failure state clears and the normal overview copy returns.
  app.api.onViewportChange({ bbox: [73, 18, 135, 54], zoom: 1 });
  await settle(app.state);
  app.api.retryOverviewUpgrade();
  await settle(app.state);
  assert.equal(app.nativeCalls.length, 1, 'collapsed viewport retry must not request native');
  assert.equal(app.state.overviewUpgradeFailed.value, false);
  assert.equal(app.helpers.precisionInfo().key, 'overview');
  app.api.unmount();
});

test('template exposes the retry button only for the overview_failed precision state', () => {
  assert.match(TEMPLATE, /data-testid="atlas-precision-retry"/);
  assert.match(TEMPLATE, /precisionInfo\.key === 'overview_failed'/);
  assert.match(TEMPLATE, /@click="retryOverviewUpgrade"/);
  // The same key drives a dedicated tag style so the failure state is visible.
  assert.match(ATLAS_SOURCE, /\.precision-tag--overview_failed\s*\{/);
  assert.match(ATLAS_SOURCE, /\.stage__precision-retry\s*\{/);
});
