/*
 * Compare / Changes object cards / TopologyEditor selection public-property display regressions.
 * Synthetic fixtures only; no network/browser.
 * Run: node --test qa/test_public_attribute_cards.mjs
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { randomBytes } from 'node:crypto';
import {
  PUBLIC_FEATURE_FIELDS,
  publicPropertyRows,
  pickPublicProperties
} from '../src/atlas/publicProperties.js';
import { isDisplayOnlyPrefecture } from '../src/atlas/displayCarriers.js';

const LEVELS = [
  {
    level: 'province',
    featureId: 'prov-110000',
    code: '110000',
    name: '合成省',
    provinceCode: '110000',
    provinceName: '合成省',
    year: 1999,
    kind: '省'
  },
  {
    level: 'prefecture',
    featureId: 'pref-110100',
    code: '110100',
    name: '合成市',
    provinceCode: '110000',
    provinceName: '合成省',
    year: 1999,
    kind: '地级市'
  },
  {
    level: 'county',
    featureId: 'county-110101',
    code: '110101',
    name: '合成区',
    provinceCode: '110000',
    provinceName: '合成省',
    year: 1999,
    kind: '市辖区'
  }
];

const INTERNAL_TOKEN = randomBytes(24).toString('hex');

const INTERNAL_FIELDS = {
  identity: { isCarrier: false, parentCode: '999999', sourceFid: 42 },
  internal_token: INTERNAL_TOKEN,
  _private: 'private-field',
  sourceGpkg: '/internal/path/T1999.gpkg',
  parentCode: '999999',
  raw: 'raw-internal-payload'
};

function publicProps(entry) {
  const result = {};
  for (const field of PUBLIC_FEATURE_FIELDS) result[field] = entry[field];
  return result;
}

function rawProps(entry) {
  return { ...publicProps(entry), ...INTERNAL_FIELDS };
}

function assertPublicOnly(value, entry, label) {
  assert.deepEqual(Object.keys(value).sort(), [...PUBLIC_FEATURE_FIELDS].sort(), `${label}: keys`);
  for (const field of PUBLIC_FEATURE_FIELDS) {
    assert.equal(value[field], entry[field], `${label}: ${field}`);
  }
  const text = JSON.stringify(value);
  for (const [key, internal] of Object.entries(INTERNAL_FIELDS)) {
    assert.equal(Object.hasOwn(value, key), false, `${label}: internal key ${key}`);
    assert.equal(text.includes(key), false, `${label}: internal key name ${key}`);
    if (typeof internal === 'string') assert.equal(text.includes(internal), false, `${label}: internal value ${internal}`);
  }
  const rowFields = publicPropertyRows(value).map((row) => row.field);
  assert.deepEqual(rowFields, PUBLIC_FEATURE_FIELDS, `${label}: canonical rows`);
}

function templateOf(source) {
  return source.split('<template>')[1].split('<style scoped>')[0];
}

function strippedScript(source) {
  const match = source.match(/<script setup>([\s\S]*?)<\/script>/);
  if (!match) throw new Error('Vue file missing script setup');
  return match[1].replace(/^import[\s\S]*?from\s+['"][^'"]+['"];?[ \t]*$/gm, '');
}

// Vite env is unavailable to new Function scripts; use an explicit false stub
// only in the test harness. The component keeps its real import.meta.env gate.
const VITE_ENV_STUB_DISABLED = Object.freeze({ VITE_LOCAL_RESEARCH_ERRATA: false });

function createCompareHarness() {
  const source = fs.readFileSync(new URL('../src/views/Compare.vue', import.meta.url), 'utf8');
  const script = strippedScript(source);
  const loc = { search: '?year=1999&to=2000&province=110000&level=province', href: 'http://localhost/compare/' };
  const computedStub = (arg) => typeof arg === 'function'
    ? { get value() { return arg(); } }
    : { get value() { return arg.get(); }, set value(v) { arg.set(v); } };
  const mocks = {
    computed: computedStub,
    ref: (value) => ({ value }),
    shallowRef: (value) => ({ value }),
    watch: () => () => {},
    onMounted() {},
    onBeforeUnmount() {},
    atlasApi: {},
    project: (lon, lat) => [Number(lon), Number(lat)],
    maritimePaths: () => [],
    maritimeSegments: [],
    toRaw: (value) => value,
    window: {
      location: loc,
      history: { state: null, replaceState() {} },
      addEventListener() {},
      removeEventListener() {},
      dispatchEvent() { return true; }
    },
    URLSearchParams,
    URL,
    AbortController,
    ResizeObserver: class { observe() {} disconnect() {} },
    setTimeout,
    clearTimeout,
    CustomEvent: class CustomEvent { constructor(type, init) { this.type = type; this.detail = init?.detail; } },
    getRememberedYear: () => null,
    latestYear: (list) => list[list.length - 1],
    loadYearOptions: async () => ({ ok: true, options: [1999, 2000] }),
    mergeYearOptions: (list) => list,
    preservedYearOptions: () => [],
    rememberSuccessfulYear: () => {},
    validYearValue: (value) => (Number.isInteger(Number(value)) ? Number(value) : null),
    yearAvailabilityErrorText: (_error, fallback) => fallback || '年份列表暂不可用',
    pickPublicProperties,
    PUBLIC_FEATURE_FIELDS,
    isDisplayOnlyPrefecture
  };
  const factory = new Function(
    ...Object.keys(mocks),
    `${script}\nreturn { selected, selectedProps, selectedPropsYear, counterpart, counterpartProps, counterpartPropsYear, counterpartPropsLabel, data, year, to };`
  );
  return { ...factory(...Object.values(mocks)), source };
}

test('publicProperties helper only returns whitelist fields without touching internal getters', () => {
  for (const entry of LEVELS) {
    const picked = pickPublicProperties(rawProps(entry));
    assertPublicOnly(picked, entry, 'helper');
  }
  let readInternal = false;
  const inherited = Object.create({ code: 'inherited-code', name: 'inherited-name' });
  inherited.featureId = 'own-id';
  inherited.name = 'own-name';
  Object.defineProperty(inherited, 'identity', {
    enumerable: true,
    get() { readInternal = true; return { isCarrier: true }; }
  });
  const picked = pickPublicProperties(inherited);
  assert.deepEqual(Object.keys(picked), ['featureId', 'name']);
  assert.equal(readInternal, false);
});

const CHINESE_LEVEL = { province: '省级', prefecture: '地级', county: '县级' };
function displayEntry(entry) {
  return { ...entry, level: CHINESE_LEVEL[entry.level] };
}

test('Compare selected and counterpart properties use the shared public whitelist, Chinese level, real years, and blank unmatched rows', () => {
  const cmp = createCompareHarness();
  const template = templateOf(cmp.source);
  for (const entry of LEVELS) {
    const leftEntry = { ...entry, year: 1999 };
    const left = { properties: rawProps(leftEntry) };
    const rightEntry = { ...entry, featureId: `${entry.featureId}-right`, name: `${entry.name}右`, year: 2000 };
    const right = { properties: rawProps(rightEntry) };
    cmp.data.value = [[left], [right]];
    cmp.selected.value = { feature: left, side: 0 };
    assertPublicOnly(cmp.selectedProps.value, displayEntry(leftEntry), `Compare selected ${entry.level}`);
    assertPublicOnly(cmp.counterpartProps.value, displayEntry(rightEntry), `Compare counterpart ${entry.level}`);
    assert.equal(cmp.selectedProps.value.level, CHINESE_LEVEL[entry.level]);
    assert.equal(cmp.counterpartProps.value.level, CHINESE_LEVEL[entry.level]);
    assert.equal(cmp.selectedProps.value.year, 1999);
    assert.equal(cmp.counterpartProps.value.year, 2000);
    assert.equal(cmp.selectedPropsYear.value, 1999);
    assert.equal(cmp.counterpartPropsYear.value, 2000);
    assert.equal(cmp.counterpartPropsLabel.value, '2000 年公开属性');
    assert.equal(cmp.counterpart.value, right);
  }
  // 未匹配另一侧时不沿用选中侧属性：八个公开字段明确留空（null → 展示为 —）。
  const unmatchedLeft = { properties: rawProps({ ...LEVELS[0], year: 1999 }) };
  cmp.data.value = [[unmatchedLeft], []];
  cmp.selected.value = { feature: unmatchedLeft, side: 0 };
  assert.equal(cmp.counterpart.value, null);
  assert.deepEqual(Object.keys(cmp.counterpartProps.value), [...PUBLIC_FEATURE_FIELDS]);
  for (const field of PUBLIC_FEATURE_FIELDS) assert.equal(cmp.counterpartProps.value[field], null);
  assert.match(cmp.counterpartPropsLabel.value, /未匹配/);
  assert.match(cmp.counterpartPropsLabel.value, /留空/);
  assert.match(cmp.source, /import\s*\{\s*pickPublicProperties,\s*PUBLIC_FEATURE_FIELDS\s*\}\s*from\s*'\.\.\/atlas\/publicProperties\.js'/);
  assert.match(cmp.source, /import\s+PublicPropertyList\s+from\s+'\.\.\/components\/PublicPropertyList\.vue'/);
  assert.match(template, /<PublicPropertyList[^>]*:properties="selectedProps"/);
  assert.match(template, /<PublicPropertyList[^>]*:properties="counterpartProps"/);
  assert.match(template, /counterpartProps\.name/);
  assert.match(template, /counterpartPropsLabel/);
  assert.doesNotMatch(template, /counterpart\.properties\?\./);
  assert.doesNotMatch(template, /selected\.value\?\.feature\?\.properties/);
});

function createChangesHarness() {
  const source = fs.readFileSync(new URL('../src/views/Changes.vue', import.meta.url), 'utf8');
  const script = strippedScript(source)
    .replace(/\bimport\.meta\.env\b/g, 'VITE_ENV_STUB_DISABLED');
  const computedStub = (arg) => typeof arg === 'function'
    ? { get value() { return arg(); } }
    : { get value() { return arg.get(); }, set value(v) { arg.set(v); } };
  const props = { embedded: false, active: true, mapYear: null, mapProvince: '' };
  const loc = { pathname: '/changes/', search: '', href: 'http://localhost/changes/' };
  const mocks = {
    VITE_ENV_STUB_DISABLED,
    computed: computedStub,
    ref: (value) => ({ value }),
    reactive: (value) => value,
    watch: () => () => {},
    nextTick: (fn) => Promise.resolve().then(fn),
    onMounted() {},
    onBeforeUnmount() {},
    defineProps: () => props,
    defineEmits: () => () => {},
    window: {
      location: loc,
      history: { state: null, replaceState() {} },
      addEventListener() {},
      removeEventListener() {},
      matchMedia: () => ({ matches: false }),
      isSecureContext: false
    },
    navigator: {},
    document: {},
    URL,
    URLSearchParams,
    AbortController,
    setTimeout,
    clearTimeout,
    pickPublicProperties,
    PUBLIC_FEATURE_FIELDS
  };
  const factory = new Function(
    ...Object.keys(mocks),
    `${script}\nreturn { normalizeObject, normalizeItem, sideCards, selected, historyState, diffState, localResearchErrataLink };`
  );
  return { ...factory(...Object.values(mocks)), source };
}

test('Changes object cards normalize only public fields and render the shared property list', () => {
  const changes = createChangesHarness();
  assert.equal(VITE_ENV_STUB_DISABLED.VITE_LOCAL_RESEARCH_ERRATA, false);
  assert.match(changes.source, /const LOCAL_RESEARCH_ERRATA_BUILD = import\.meta\.env\.VITE_LOCAL_RESEARCH_ERRATA === '1'/);
  assert.equal(changes.localResearchErrataLink.value, '');
  const template = templateOf(changes.source);
  for (const entry of LEVELS) {
    const raw = {
      id: `event-${entry.level}`,
      year: '2020',
      title: `${entry.name}变更`,
      type: 'name',
      province: '110000',
      name: entry.name,
      code: entry.code,
      level: entry.level,
      source: '合成来源',
      beforeName: '旧名称',
      beforeCode: entry.code,
      afterName: entry.name,
      afterCode: entry.code,
      before: rawProps({ ...entry, year: 2019, featureId: `${entry.featureId}-before` }),
      after: rawProps(entry),
      internal_event_token: 'event-secret'
    };
    const item = changes.normalizeItem(raw);
    assert.equal(Object.hasOwn(item, 'internal_event_token'), false, 'normalizeItem must drop unknown item fields');
    assert.deepEqual(
      Object.keys(item).sort(),
      ['after', 'afterCode', 'afterName', 'before', 'beforeCode', 'beforeName', 'code', 'id', 'level', 'name', 'province', 'source', 'title', 'type', 'year'].sort()
    );
    changes.historyState.items = [item];
    changes.historyState.selectedId = item.id;
    const cards = changes.sideCards.value;
    assert.equal(cards.length, 2);
    const beforeEntry = { ...entry, year: 2019, featureId: `${entry.featureId}-before` };
    const asText = (value) => Object.fromEntries(
      PUBLIC_FEATURE_FIELDS.map((field) => [field, String(value[field])])
    );
    assertPublicOnly(cards[0].properties, asText(beforeEntry), `Changes before ${entry.level}`);
    assertPublicOnly(cards[1].properties, asText(entry), `Changes after ${entry.level}`);
    assert.match(INTERNAL_TOKEN, /^[0-9a-f]{48}$/, 'runtime synthetic token must be high-entropy hex');
    assert.equal(JSON.stringify(cards).includes('internal_token'), false);
    assert.equal(JSON.stringify(cards).includes(INTERNAL_TOKEN), false, 'original internal_token value must not leak');
  }
  assert.match(changes.source, /import\s*\{\s*pickPublicProperties,\s*PUBLIC_FEATURE_FIELDS\s*\}\s*from\s*'\.\.\/atlas\/publicProperties\.js'/);
  assert.match(changes.source, /import\s+PublicPropertyList\s+from\s+'\.\.\/components\/PublicPropertyList\.vue'/);
  assert.match(template, /<PublicPropertyList[\s\S]*?:properties="card\.properties"/);
  assert.match(template, /v-if="card\.object"/);
  assert.doesNotMatch(template, /card\.meta/);
  assert.doesNotMatch(template, /card\.object\?\.featureId/);
  assert.doesNotMatch(template, /object-details/);
});

function createTopologyHarness() {
  const source = fs.readFileSync(new URL('../src/editor/TopologyEditor.vue', import.meta.url), 'utf8');
  const script = strippedScript(source);
  const loc = { pathname: '/edit/', search: '?year=1999&level=county&province=440000', href: 'http://localhost/edit/?year=1999&level=county&province=440000' };
  const mocks = {
    computed: (arg) => ({ get value() { return arg(); } }),
    ref: (value) => ({ value }),
    nextTick: () => Promise.resolve(),
    onMounted() {},
    onBeforeUnmount() {},
    window: {
      location: loc,
      history: { state: null, replaceState() {} },
      addEventListener() {},
      removeEventListener() {},
      confirm: () => true
    },
    URL,
    URLSearchParams,
    AbortController,
    CustomEvent: class CustomEvent { constructor(type, init) { this.type = type; this.detail = init?.detail; } },
    setTimeout,
    clearTimeout,
    fetchCatalog: async () => ({ levels: {} }),
    loadLayer: async () => [],
    applyOperation: (features) => features,
    TopologyCanvas: { name: 'TopologyCanvas' },
    TopologySubmit: { name: 'TopologySubmit' },
    FULL_YEAR_OPTIONS: [1999, 2000],
    getRememberedYear: () => null,
    latestYear: (list) => list[list.length - 1],
    loadYearOptions: async () => ({ ok: true, options: [1999, 2000] }),
    mergeYearOptions: (list) => list,
    preservedYearOptions: () => [],
    rememberSuccessfulYear: () => {},
    validYearValue: (value) => (Number.isInteger(Number(value)) ? Number(value) : null),
    yearAvailabilityErrorText: (_error, fallback) => fallback || '年份列表暂不可用',
    pickPublicProperties
  };
  const factory = new Function(
    ...Object.keys(mocks),
    `${script}\nreturn { selected, selectedProperties, features, selectedId };`
  );
  return { ...factory(...Object.values(mocks)), source };
}

test('PublicPropertyList renders one canonical row per public field', () => {
  const source = fs.readFileSync(new URL('../src/components/PublicPropertyList.vue', import.meta.url), 'utf8');
  assert.match(source, /import\s*\{\s*publicPropertyRows\s*\}\s*from\s*'\.\.\/atlas\/publicProperties\.js'/);
  assert.match(source, /v-for="row in rows"/);
  assert.match(source, /:data-field="row\.field"/);
  assert.match(source, /<dt>\{\{\s*row\.label\s*\}\}<\/dt>/);
  assert.match(source, /<dd>\{\{\s*row\.value\s*\}\}<\/dd>/);
});

test('TopologyEditor selection exposes only public fields and renders the shared property list', () => {
  const editor = createTopologyHarness();
  const template = templateOf(editor.source);
  for (const entry of LEVELS) {
    const feature = { type: 'Feature', properties: rawProps(entry), geometry: null };
    editor.features.value = [feature];
    editor.selectedId.value = entry.featureId;
    assert.equal(editor.selected.value, feature);
    assertPublicOnly(editor.selectedProperties.value, entry, `TopologyEditor ${entry.level}`);
  }
  assert.match(editor.source, /import\s*\{\s*pickPublicProperties\s*\}\s*from\s*'\.\.\/atlas\/publicProperties\.js'/);
  assert.match(editor.source, /import\s+PublicPropertyList\s+from\s+'\.\.\/components\/PublicPropertyList\.vue'/);
  assert.match(template, /<PublicPropertyList[\s\S]*?:properties="selectedProperties"/);
  assert.match(template, /selectedProperties\.name/);
  assert.doesNotMatch(template, /selected\?\.properties/);
  assert.doesNotMatch(template, /selected\.properties/);
  assert.doesNotMatch(template, /代码：\{\{\s*selected/);
});
