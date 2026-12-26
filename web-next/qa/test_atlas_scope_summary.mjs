/*
 * D04 Atlas scope-summary regression.
 * Verifies the safe summary contract: complete-scope shared summaries only,
 * complete local drill summaries only, explicit partial/error/empty states,
 * and mobile/sidebar overflow guards. No build/network/browser required.
 * Run: node --test qa/test_atlas_scope_summary.mjs
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import { resolveDrillFeatures } from '../src/atlas/drilldown.js';
import { resolveUnitSummaryView, summarizeUnitFeatures, unitSummaryKey } from '../src/atlas/unitCategorySummary.js';

const atlasSource = fs.readFileSync(new URL('../src/views/Atlas.vue', import.meta.url), 'utf8');
const componentSource = fs.readFileSync(new URL('../src/components/UnitCountSummary.vue', import.meta.url), 'utf8');
const templateOf = (source) => {
  const start = source.indexOf('<template>');
  const end = source.lastIndexOf('</template>');
  return start >= 0 && end > start ? source.slice(start, end + '</template>'.length) : '';
};
const styleOf = (source) => {
  const start = source.indexOf('<style');
  const end = source.lastIndexOf('</style>');
  return start >= 0 && end > start ? source.slice(start, end + '</style>'.length) : '';
};

function makeAtlas() {
  const scriptMatch = atlasSource.match(/<script setup>([\s\S]*?)<\/script>/);
  assert.ok(scriptMatch, 'Atlas.vue must have script setup');
  const script = scriptMatch[1].replace(/^import[\s\S]*?from\s+['"][^'"]+['"];?[ \t]*$/gm, '');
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
    history: { state: null, replaceState() {} },
    addEventListener() {},
    removeEventListener() {},
    dispatchEvent() { return true; },
  };
  const ref = (value) => ({ value });
  const computed = (fn) => ({ get value() { return fn(); } });
  const host = {
    ref, computed, watch: () => {}, nextTick: () => Promise.resolve(),
    onMounted() {}, onBeforeUnmount() {},
    window: windowMock, URL, URLSearchParams, AbortController,
    CustomEvent: class CustomEvent { constructor(type, init) { this.type = type; this.detail = init?.detail; } },
    setTimeout, clearTimeout, console,
    FALLBACK_YEARS: [1999, 2000],
    fetchCatalog: async () => ({ year: 1999, sourceYear: 1999, inherited: false, levels: { province: [] } }),
    fetchReviews: async () => [],
    fetchYears: async () => [1999, 2000],
    fetchNativeLevelCounts: async () => null,
    prepareNativeFeatures: async () => ({}),
    prepareNativeMetaAndCounts: async () => ({}),
    fetchNativeFeatures: async () => ({ year: 1999, level: 'province', province: 'all', features: [], precision: 'native', rootVersion: 'r'.repeat(64) }),
    isAbortError: (error) => Boolean(error && (error.aborted || error.name === 'AbortError')),
    nativeAvailableYears: () => [1999, 2000],
    nativeAllowsCompleteScopeAll: () => false,
    qualityNotices: () => [],
    buildScene: () => ({ bbox: null }),
    project: (lon, lat) => [Number(lon) * 100, Number(lat) * 100],
    geometryGate: () => false,
    isGeometryProposal: () => false,
    looksLikeGeometry: () => false,
    proposalFeatureId: () => '',
    PUBLIC_FEATURE_FIELDS: [],
    PUBLIC_FEATURE_LABELS: {},
    formatPublicValue: (value) => String(value == null ? '' : value),
    pickPublicProperties: (properties) => properties || {},
    drillLevelLabel: (value) => value === 'province' ? '省级' : value === 'prefecture' ? '地级' : value === 'county' ? '县级' : '',
    drillReturnTarget: () => null,
    nextDrillLevel: (value) => value === 'province' ? 'prefecture' : value === 'prefecture' ? 'county' : '',
    normalizeDrillLevel: (value) => ['province', 'prefecture', 'county'].includes(String(value || '')) ? String(value) : '',
    resolveDrillFeatures,
    createParentRelationLoader: () => ({ load: async () => null, clearCache() {} }),
  };
  const context = vm.createContext(host);
  const expose = `\n;globalThis.__atlas = {
    state: {
      booted, year, level, province, features, featuresKey, featuresLoading, featuresError,
      catalogLoading, catalogError, precision, nativeContract, nativeContractStateName,
      nativeCountsLoading, nativeCountsError, drillParent, drillParentFeature, drillParentError,
      drillParentLoading, drillRelation, drillRelationProvince, drillRelationLoading
    },
    helpers: {
      scopeLabel: () => currentScopeLabel.value,
      summaryState: () => unitSummaryState.value,
      drillResolution: () => drillResolution.value
    }
  };`;
  vm.runInContext(script + expose, context, { filename: 'Atlas.vue#d04-scope' });
  return context.__atlas;
}

function feature(level, code, provinceCode, year = 1999, featureId = `${level}-${code}`) {
  const props = { featureId, code, name: `${level}-${code}`, level, provinceCode, provinceName: provinceCode, year, kind: level === 'province' ? '省' : level === 'prefecture' ? '地级市' : '县' };
  return {
    type: 'Feature',
    ...props,
    properties: props,
    geometry: { type: 'Polygon', coordinates: [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]] },
  };
}

test('scope summary source contract: lazy component, complete-only states, concise copy, mobile overflow guards', () => {
  const template = templateOf(atlasSource);
  const style = styleOf(atlasSource);
  assert.match(atlasSource, /const UnitCountSummary = typeof defineAsyncComponent === 'function'/);
  assert.match(atlasSource, /defineAsyncComponent\(\(\) => import\('\.\.\/components\/UnitCountSummary\.vue'\)\)/);
  assert.doesNotMatch(atlasSource, /import\s+UnitCountSummary\s+from/);
  assert.doesNotMatch(atlasSource, /from\s+['"]\.\.\/atlas\/unitCategorySummary\.js['"]/,
    'Atlas must not statically bundle the 790KB summary data');
  assert.match(template, /data-testid="atlas-scope-summary"/);
  assert.match(template, /role="note" aria-live="polite"/);
  assert.match(template, /v-if="unitSummaryState\.mode === 'shared'"/);
  assert.match(template, /v-else-if="unitSummaryState\.mode === 'local'"/);
  assert.match(template, /:scope="unitSummaryState\.scope"/);
  assert.match(template, /:features="unitSummaryState\.features"/);
  assert.match(template, /compact/);
  assert.doesNotMatch(atlasSource, /native-feature-attributes|featureAttributes|AtlasFeatureAttributes|selectedProperties/);
  assert.doesNotMatch(template, /基底统计|00 载体|实际绘图/);
  // state copy stays concise (no long permanent paragraph)
  for (const copy of ['统计暂不可用', '所选上级暂不可用', '局部范围，暂不显示总数', '下钻范围待确认，暂不显示总数',
    '当前范围信息不完整', '部分覆盖，暂不显示全国总数', '该层暂无单位', '该层暂无下级单位']) {
    assert.ok(atlasSource.includes(copy), `missing concise state copy: ${copy}`);
  }
  assert.doesNotMatch(atlasSource, /局部加载或下钻绑定不完整|未显示当前范围法定单位总数/,
    'legacy long partial wording must not remain');

  const summaryRule = style.match(/\.rail__summary\s*\{([\s\S]*?)\}/)?.[1] || '';
  assert.ok(summaryRule, '.rail__summary CSS rule must exist');
  assert.match(summaryRule, /min-width:\s*0/);
  assert.match(summaryRule, /max-width:\s*100%/);
  assert.match(summaryRule, /box-sizing:\s*border-box/);
  assert.match(summaryRule, /overflow-wrap:\s*anywhere/);
  assert.match(style, /@media\s*\(max-width:\s*860px\)\s*\{[\s\S]*?\.rail__summary\s*\{[\s\S]*?flex:\s*1 1 100%[\s\S]*?width:\s*100%/);
  assert.match(style, /@media\s*\(max-width:\s*860px\)\s*\{[\s\S]*?\.rail__summary-scope\s*\{[\s\S]*?text-overflow:\s*ellipsis[\s\S]*?white-space:\s*nowrap/);
  assert.match(style, /\.rail__summary\s*:deep\(\.unit-summary__categories li\)\s*\{[\s\S]*?max-width:\s*100%[\s\S]*?white-space:\s*normal[\s\S]*?overflow-wrap:\s*anywhere/);
  assert.match(style, /\.rail__summary\s*:deep\(\.unit-summary\)\s*\{[\s\S]*?min-width:\s*0[\s\S]*?max-width:\s*100%/);
});

test('UnitCountSummary supports complete local features and explicit special/carrier/unclassified/empty copy', () => {
  assert.match(componentSource, /import \{[^}]*summarizeUnitFeatures[^}]*\} from '\.\.\/atlas\/unitCategorySummary\.js'/);
  assert.match(componentSource, /features:\s*\{\s*type:\s*Array,\s*default:\s*null\s*\}/);
  assert.match(componentSource, /Array\.isArray\(props\.features\)/);
  assert.match(componentSource, /summarizeUnitFeatures\(props\.features,\s*\{\s*year:\s*props\.year,\s*level:\s*props\.level\s*\}\)/);
  assert.match(componentSource, /特殊面\/载体/);
  assert.match(componentSource, /不计入法定单位/);
  assert.match(componentSource, /该层暂无单位（法定单位 0 个）/);
  assert.match(componentSource, /categories/);
  assert.doesNotMatch(componentSource, /v-html|featureId|R2载体/);
});

test('behavior: complete scopes get shared/local summaries; partial/error/unknown/empty are distinct', () => {
  const app = makeAtlas();
  const s = app.state;
  const summary = () => app.helpers.summaryState();

  // Loading / boot state is explicit.
  s.booted.value = false;
  assert.equal(summary().mode, 'loading');

  // Partial national coverage: never show a national legal-unit total from incomplete rows.
  s.booted.value = true;
  s.year.value = 1999;
  s.level.value = 'province';
  s.province.value = 'all';
  s.featuresLoading.value = false;
  s.featuresError.value = '';
  s.catalogError.value = '';
  s.features.value = [feature('province', '110000', '110000'), feature('province', '120000', '120000')];
  s.featuresKey.value = '1999|province|all';
  s.precision.value = 'native';
  s.nativeContract.value = { fullCoverage: false, partial: true };
  s.nativeContractStateName.value = 'partial';
  s.level.value = 'province';
  s.province.value = 'all';
  let st = summary();
  assert.equal(st.mode, 'partial');
  assert.match(st.text, /部分覆盖，暂不显示全国总数/);
  assert.match(app.helpers.scopeLabel(), /部分范围/);
  assert.doesNotMatch(JSON.stringify(st), /\d{2,}/);

  // Missing contract must not label the map as "全国".
  s.nativeContract.value = null;
  s.nativeContractStateName.value = '';
  assert.match(app.helpers.scopeLabel(), /部分范围/);
  st = summary();
  assert.equal(st.mode, 'partial');
  assert.match(st.text, /当前范围信息不完整|局部范围/);

  // Non-native/mixed coverage: partial state, no numbers.
  s.nativeContract.value = { fullCoverage: false, partial: true };
  s.nativeContractStateName.value = 'partial';
  s.precision.value = 'mixed';
  st = summary();
  assert.equal(st.mode, 'partial');
  assert.doesNotMatch(JSON.stringify(st), /\d{2,}/);

  // Complete single province uses the shared aggregate component.
  s.precision.value = 'native';
  s.province.value = '110000';
  s.featuresKey.value = '1999|province|110000';
  s.features.value = [feature('province', '110000', '110000')];
  st = summary();
  assert.equal(st.mode, 'shared');
  assert.equal(st.scope, '110000');
  assert.match(app.helpers.scopeLabel(), /北京|110000/);

  // Complete national range uses shared aggregate only when full coverage is true.
  s.province.value = 'all';
  s.featuresKey.value = '1999|province|all';
  s.features.value = [feature('province', '110000', '110000')];
  s.nativeContract.value = { fullCoverage: true, partial: false };
  s.nativeContractStateName.value = 'native';
  st = summary();
  assert.equal(st.mode, 'shared');
  assert.equal(st.scope, 'all');
  assert.match(app.helpers.scopeLabel(), /全国/);

  // Legal empty scope is explicit empty, not a fallback total or error.
  s.features.value = [];
  s.featuresKey.value = '1999|province|all';
  st = summary();
  assert.equal(st.mode, 'empty');
  assert.match(st.text, /该层暂无单位/);

  // Load failure with empty features is an error, never "0 units".
  s.featuresError.value = 'network down';
  st = summary();
  assert.equal(st.mode, 'error');
  assert.match(st.text, /统计暂不可用/);
  assert.doesNotMatch(st.text, /0 个|暂无单位/);
  s.featuresError.value = '';

  // Loading overrides a previously complete scope.
  s.features.value = [feature('province', '110000', '110000')];
  s.featuresLoading.value = true;
  assert.equal(summary().mode, 'loading');

  // Completed province->prefecture drill uses local visible features only.
  s.featuresLoading.value = false;
  s.level.value = 'prefecture';
  s.province.value = '110000';
  s.year.value = 1999;
  s.featuresKey.value = '1999|prefecture|110000';
  s.drillParent.value = { level: 'province', featureId: 'province-110000', code: '110000', provinceCode: '110000', name: '北京市', year: 1999 };
  s.features.value = [feature('prefecture', '110100', '110000')];
  st = summary();
  assert.equal(st.mode, 'local');
  assert.equal(st.features.length, 1);
  assert.match(app.helpers.scopeLabel(), /北京市|110000/);

  // Even precision native is not enough for drill completeness when scope key mismatches.
  s.featuresKey.value = '1999|prefecture|all';
  st = summary();
  assert.equal(st.mode, 'partial');
  s.featuresKey.value = '1999|prefecture|110000';

  // Unbound/partial prefecture -> county drill never shows a guessed total.
  s.level.value = 'county';
  s.province.value = '110000';
  s.featuresKey.value = '1999|county|110000';
  s.drillParent.value = { level: 'prefecture', featureId: 'pref-x', code: '110100', provinceCode: '110000', name: '某市', year: 1999 };
  s.drillParentFeature.value = null;
  s.drillRelation.value = null;
  s.features.value = [feature('county', '110101', '110000')];
  st = summary();
  assert.equal(st.mode, 'partial');
  assert.match(st.text, /下钻范围待确认，暂不显示总数/);

  // Features error inside drill is error, not partial/empty numbers.
  s.featuresError.value = 'failed';
  st = summary();
  assert.equal(st.mode, 'error');
  assert.match(st.text, /统计暂不可用/);
  s.featuresError.value = '';

  // Explicit no_lower_level is an explicit empty layer, not a fallback total.
  s.drillParentFeature.value = feature('prefecture', '110100', '110000', 1999, 'pref-x');
  s.drillRelationProvince.value = '110000';
  s.drillRelation.value = {
    schema: 'ctamap.public-parent-relation.compact.v1', year: 1999, sourceVersionId: 's'.repeat(64),
    prefectures: { 'pref-x': { childCount: 0, noLowerLevel: true, childrenStatus: 'no_lower_level' } },
    counties: {},
  };
  s.features.value = [];
  st = summary();
  assert.equal(app.helpers.drillResolution().binding, 'no_lower_level');
  assert.equal(st.mode, 'empty');
  assert.match(st.text, /该层暂无下级单位/);
});

// ---- scope-followup r2: shared summary decoupling/gates ----
function makeUnitSummary(props) {
  const componentSource = fs.readFileSync(new URL('../src/components/UnitCountSummary.vue', import.meta.url), 'utf8');
  const scriptMatch = componentSource.match(/<script setup>([\s\S]*?)<\/script>/);
  assert.ok(scriptMatch, 'UnitCountSummary.vue script setup missing');
  let script = scriptMatch[1].replace(/^import[\s\S]*?from\s+['"][^'"]+['"];?[ \t]*$/gm, '');
  script = script.replace(/const props = defineProps\([\s\S]*?\n\}\)\n/, 'const props = __props\n');
  const context = vm.createContext({
    computed: (fn) => ({ get value() { return fn(); } }),
    __props: props,
    resolveUnitSummaryView,
    summarizeUnitFeatures,
    unitSummaryKey,
    console,
  });
  vm.runInContext(script + '\n;globalThis.__unitSummary = { summaryKey, view };', context, { filename: 'UnitCountSummary.vue#r2' });
  return context.__unitSummary;
}

function unitScopeFeature(year, level, code, provinceCode, kind, suffix) {
  const props = {
    featureId: `${year}-${level}-${code}-${suffix || kind}`,
    code,
    name: `${level}-${code}`,
    level,
    provinceCode,
    provinceName: provinceCode,
    year,
    kind,
  };
  return { type: 'Feature', properties: props };
}

function beijingCounty1999Features() {
  const list = [];
  for (let i = 0; i < 6; i += 1) list.push(unitScopeFeature(1999, 'county', `1101${10 + i}`, '110000', '县', i));
  for (let i = 0; i < 12; i += 1) list.push(unitScopeFeature(1999, 'county', `1101${30 + i}`, '110000', '市辖区', i));
  return list;
}

test('shared summary keeps scope key and uses raw scope-bound features, not nativeCounts state', () => {
  const template = templateOf(atlasSource);
  const marker = 'v-if="unitSummaryState.mode === \'shared\'"';
  const at = template.indexOf(marker);
  assert.ok(at >= 0);
  const start = template.lastIndexOf('<UnitCountSummary', at);
  const end = template.indexOf('/>', at);
  const tag = template.slice(start, end + 2);
  assert.match(tag, /:features="features"/);
  assert.match(tag, /\bshared\b/);
  assert.doesNotMatch(tag, /nativeCountsError|nativeCountsLoading/);

  const us = makeUnitSummary({
    year: 1999, level: 'county', scope: '110000', features: beijingCounty1999Features(), shared: true,
  });
  assert.equal(us.summaryKey.value, '1999|county|110000');
});

test('normal 1999 Beijing county shared summary displays static ready counts', () => {
  const us = makeUnitSummary({
    year: 1999, level: 'county', scope: '110000', features: beijingCounty1999Features(), shared: true,
  });
  const view = us.view.value;
  assert.equal(view.state, 'ready');
  assert.equal(view.summary.year, 1999);
  assert.equal(view.summary.level, 'county');
  assert.equal(view.summary.scope, '110000');
  assert.equal(view.summary.normalCount, 18);
  assert.equal(view.summary.specialCount, 0);
  assert.equal(view.summary.total, 18);
  assert.deepEqual(view.summary.categories, [{ label: '县', count: 6 }, { label: '市辖区', count: 12 }]);
});

test('partial nationwide coverage still cannot masquerade as a complete total', () => {
  const app = makeAtlas();
  const s = app.state;
  s.booted.value = true;
  s.year.value = 1999;
  s.level.value = 'province';
  s.province.value = 'all';
  s.featuresLoading.value = false;
  s.featuresError.value = '';
  s.catalogError.value = '';
  s.features.value = [feature('province', '110000', '110000'), feature('province', '120000', '120000')];
  s.featuresKey.value = '1999|province|all';
  s.precision.value = 'native';
  s.nativeContract.value = { fullCoverage: false, partial: true };
  s.nativeContractStateName.value = 'partial';
  const st = app.helpers.summaryState();
  assert.equal(st.mode, 'partial');
  assert.match(st.text, /部分覆盖，暂不显示全国总数/);
  assert.doesNotMatch(JSON.stringify(st), /\d{2,}/);
});

test('shared summary refuses quantity mismatch instead of showing a complete total', () => {
  const partial = beijingCounty1999Features().slice(0, 9);
  const us = makeUnitSummary({
    year: 1999, level: 'county', scope: '110000', features: partial, shared: true,
  });
  const view = us.view.value;
  assert.equal(view.state, 'unavailable');
  assert.equal(view.summary, null);
  assert.match(view.message, /当前范围要素数量与统计口径不一致，暂不显示总数。/);
});

test('shared summary refuses equal total but special/carrier split mismatch', () => {
  const list = [];
  for (let i = 0; i < 9; i += 1) list.push(unitScopeFeature(1981, 'county', `1102${10 + i}`, '110000', '县', i));
  for (let i = 0; i < 10; i += 1) list.push(unitScopeFeature(1981, 'county', `1102${30 + i}`, '110000', '区', i));
  list.push(unitScopeFeature(1981, 'county', '110000', '110000', '', 'carrier'));
  const us = makeUnitSummary({
    year: 1981, level: 'county', scope: '110000', features: list, shared: true,
  });
  const view = us.view.value;
  assert.equal(view.state, 'unavailable');
  assert.equal(view.summary, null);
  assert.match(view.message, /当前范围要素数量与统计口径不一致，暂不显示总数。/);
});

test('shared summary preserves original missing-static-data message', () => {
  const us = makeUnitSummary({
    year: 1999, level: 'county', scope: '999999', features: [], shared: true,
  });
  const view = us.view.value;
  assert.equal(view.state, 'unavailable');
  assert.equal(view.summary, null);
  assert.equal(view.message, '该年份或范围暂无完整统计数据。');
});

test('shared summary preserves loading and error states', () => {
  const base = { year: 1999, level: 'county', scope: '110000', features: beijingCounty1999Features(), shared: true };
  assert.equal(makeUnitSummary({ ...base, loading: true }).view.value.state, 'loading');
  assert.equal(makeUnitSummary({ ...base, error: '统计暂不可用，请稍后重试。' }).view.value.state, 'error');
});

test('1985 Beijing county shared summary is ready after registered carrier kind normalization', () => {
  const list = [];
  for (let i = 0; i < 9; i += 1) list.push(unitScopeFeature(1985, 'county', `1102${21 + i}`, '110000', '县', i));
  for (let i = 0; i < 10; i += 1) list.push(unitScopeFeature(1985, 'county', `1101${11 + i}`, '110000', '区', i));
  list.push(unitScopeFeature(1985, 'county', '110000', '110000', '覆盖载体', 'carrier'));
  const us = makeUnitSummary({
    year: 1985, level: 'county', scope: '110000', features: list, shared: true,
  });
  const view = us.view.value;
  assert.equal(view.state, 'ready');
  assert.equal(view.summary.normalCount, 19);
  assert.equal(view.summary.specialCount, 1);
  assert.equal(view.summary.total, 20);
});

test('unregistered blank-kind row still refuses shared summary (no mechanical carrier classification)', () => {
  const list = [];
  for (let i = 0; i < 9; i += 1) list.push(unitScopeFeature(1985, 'county', `1102${21 + i}`, '110000', '县', i));
  for (let i = 0; i < 10; i += 1) list.push(unitScopeFeature(1985, 'county', `1101${11 + i}`, '110000', '区', i));
  list.push(unitScopeFeature(1985, 'county', '110299', '110000', '', 'mystery'));
  const us = makeUnitSummary({
    year: 1985, level: 'county', scope: '110000', features: list, shared: true,
  });
  const view = us.view.value;
  assert.equal(view.state, 'unavailable');
  assert.equal(view.summary, null);
  assert.match(view.message, /当前范围要素数量与统计口径不一致/);
});
