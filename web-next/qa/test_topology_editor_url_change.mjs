/*
 * TopologyEditor ctamap:url-change regressions (synthetic, no network/browser).
 * Covers year/level/province URL switches, malformed URL input, stale local
 * state cleanup, late old responses, and listener cleanup on unmount.
 * Run: node --test qa/test_topology_editor_url_change.mjs
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { computed, nextTick, ref } from 'vue';
import * as yearAvailability from '../src/atlas/yearAvailability.js';

const LEVELS = ['province', 'prefecture', 'county'];

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

function waitFor(predicate, label = 'condition', timeoutMs = 2000) {
  const deadline = Date.now() + timeoutMs;
  while (!predicate()) {
    if (Date.now() > deadline) throw new Error(`Timed out waiting for ${label}`);
    return new Promise((resolve) => setTimeout(resolve, 2)).then(() => waitFor(predicate, label, timeoutMs));
  }
  return Promise.resolve();
}

function abortError() {
  const error = new Error('aborted');
  error.name = 'AbortError';
  error.aborted = true;
  return error;
}

function catalogFor(year) {
  const all = [
    { code: '110000', name: '合成省甲', count: 1, bbox: [115, 39, 117, 41] },
    { code: '120000', name: '合成省乙', count: 1, bbox: [117, 39, 119, 41] },
    { code: '440000', name: '合成省丙', count: 1, bbox: [113, 22, 115, 24] },
    { code: '330000', name: '合成省丁', count: 1, bbox: [120, 29, 122, 31] },
  ];
  return {
    year: Number(year), sourceYear: Number(year), inherited: false,
    levels: Object.fromEntries(LEVELS.map((level) => [level, all.map((entry) => ({ ...entry }))])),
  };
}

function featureFor(year, level, province) {
  const code = province && province !== 'all' ? province : '110000';
  return {
    type: 'Feature',
    properties: {
      featureId: `f-${year}-${level}-${province}`,
      code,
      name: `合成地区-${year}-${level}-${province}`,
      year: Number(year),
      level,
      provinceCode: code,
      provinceName: '合成省',
      version: 1,
    },
    geometry: { type: 'Polygon', coordinates: [[[115, 39], [117, 39], [117, 41], [115, 41], [115, 39]]] },
  };
}

function createEditor({
  search = '/edit/?year=1999&level=county&province=440000',
  yearOptions = [1999, 2000, 2001, 2002],
  rememberedYear = null,
} = {}) {
  const source = fs.readFileSync(new URL('../src/editor/TopologyEditor.vue', import.meta.url), 'utf8');
  const scriptMatch = source.match(/<script setup>([\s\S]*?)<\/script>/);
  if (!scriptMatch) throw new Error('TopologyEditor.vue missing script setup');
  // Strip imports: the script setup relies on module bindings supplied as mocks.
  const stripped = scriptMatch[1].replace(/^import[\s\S]*?from\s+['"][^'"]+['"];?[ \t]*$/gm, '');
  assert.equal(/^import\s/m.test(stripped), false, 'all TopologyEditor imports must be stubbed');

  const initialUrl = new URL(search, 'http://localhost');
  const loc = { pathname: initialUrl.pathname, search: initialUrl.search };
  const listeners = new Map();
  const historyCalls = [];
  let reloads = 0;
  let assigns = 0;
  const windowMock = {
    location: {
      get pathname() { return loc.pathname; },
      get search() { return loc.search; },
      get href() { return `http://localhost${loc.pathname}${loc.search}`; },
      get hostname() { return 'localhost'; },
      assign(next) {
        assigns += 1;
        const url = new URL(String(next), 'http://localhost');
        loc.pathname = url.pathname;
        loc.search = url.search;
      },
      reload() { reloads += 1; },
    },
    history: {
      state: null,
      replaceState(state, _title, next) {
        this.state = state;
        const url = new URL(String(next), 'http://localhost');
        loc.pathname = url.pathname;
        loc.search = url.search;
        historyCalls.push({ type: 'replaceState', url: url.pathname + url.search });
      },
      pushState(state, _title, next) {
        this.state = state;
        const url = new URL(String(next), 'http://localhost');
        loc.pathname = url.pathname;
        loc.search = url.search;
        historyCalls.push({ type: 'pushState', url: url.pathname + url.search });
      },
    },
    addEventListener(type, handler) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(handler);
    },
    removeEventListener(type, handler) {
      listeners.get(type)?.delete(handler);
    },
    confirm: () => true,
    setTimeout,
    clearTimeout,
  };

  const lifecycle = { mounted: [], unmounted: [] };
  const catalogCalls = [];
  const layerCalls = [];
  const overrides = { catalogHook: null, layerHook: null, yearOptionsHook: null, yearOptions: [...yearOptions] };
  const memory = { year: rememberedYear };

  const mocks = {
    ref,
    computed,
    nextTick,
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
    TopologyCanvas: { name: 'TopologyCanvas' },
    TopologySubmit: { name: 'TopologySubmit' },
    applyOperation: (features) => JSON.parse(JSON.stringify(features)),
    __lifecycle: lifecycle,
    FULL_YEAR_OPTIONS: yearAvailability.FULL_YEAR_OPTIONS,
    validYearValue: yearAvailability.validYearValue,
    latestYear: yearAvailability.latestYear,
    mergeYearOptions: yearAvailability.mergeYearOptions,
    preservedYearOptions: yearAvailability.preservedYearOptions,
    yearAvailabilityErrorText: yearAvailability.yearAvailabilityErrorText,
    getRememberedYear: () => memory.year,
    rememberSuccessfulYear: (_key, year) => { memory.year = year; },
    loadYearOptions: async (signal) => {
      if (signal?.aborted) throw abortError();
      if (overrides.yearOptionsHook) return overrides.yearOptionsHook(signal);
      return { ok: true, options: [...overrides.yearOptions], error: null };
    },
    fetchCatalog: async (year, signal) => {
      const record = { year: Number(year), signal };
      catalogCalls.push(record);
      if (signal?.aborted) throw abortError();
      if (overrides.catalogHook) return overrides.catalogHook(record);
      return catalogFor(record.year);
    },
    loadLayer: async (year, level, province, signal) => {
      const record = { year: Number(year), level: String(level), province: String(province), signal };
      layerCalls.push(record);
      if (signal?.aborted) throw abortError();
      if (overrides.layerHook) return overrides.layerHook(record);
      return [featureFor(record.year, record.level, record.province)];
    },
  };

  const factory = new Function(...Object.keys(mocks), `${stripped}
    return {
      initialize, load, changeScope, selectFeature, retryYears, onUrlChange,
      state: {
        year, level, province, selectedId, search, mode, line, splitName, splitCode,
        ops, redoStack, features, original, catalog, loading, error, notice, toolHint,
        submitDraftDirty, yearLookup, yearError, availableYears, years, yearAvailabilityNote,
        submitting, dirty, options, canvas, submitForm
      },
      lifecycle: __lifecycle,
      helpers: {
        getInitialExplicitYear: () => initialExplicitYear,
        getRequestId: () => requestId,
        getDisposed: () => disposed,
        getYearsController: () => yearsController,
      },
    };`);
  const component = factory(...Object.values(mocks));
  const mounted = () => { for (const fn of lifecycle.mounted) fn(); };
  const unmounted = () => { for (const fn of lifecycle.unmounted) fn(); };
  const dispatchUrlChange = (next) => {
    if (next.includes('/edit/')) {
      const url = new URL(next, 'http://localhost');
      loc.pathname = url.pathname;
      loc.search = url.search;
    } else {
      loc.search = next;
    }
    const handlers = [...(listeners.get('ctamap:url-change') || [])];
    for (const handler of handlers) handler();
    return handlers.length;
  };
  const currentQuery = () => new URL(`http://localhost${loc.pathname}${loc.search}`).searchParams;
  const settle = async () => {
    await waitFor(() => !component.state.loading.value, 'editor load settle');
    await nextTick();
  };
  return {
    source,
    component,
    state: component.state,
    catalogCalls,
    layerCalls,
    historyCalls,
    listeners,
    overrides,
    mounted,
    unmounted,
    dispatchUrlChange,
    currentQuery,
    settle,
    url: () => `http://localhost${loc.pathname}${loc.search}`,
    reloads: () => reloads,
    assigns: () => assigns,
  };
}

function staleEditorState(editor) {
  const { state, component } = editor;
  component.selectFeature('f-2000-province-110000');
  state.search.value = '残留搜索';
  state.mode.value = 'split';
  state.line.value = [[1, 2], [3, 4]];
  state.splitName.value = '残留名称';
  state.splitCode.value = 'RESIDUAL';
  state.ops.value.push({ op: { type: 'move' }, before: [], after: [] });
  state.redoStack.value.push({ op: { type: 'insert' }, before: [], after: [] });
  state.submitDraftDirty.value = true;
  state.notice.value = '旧提示';
  state.error.value = '旧错误';
  state.toolHint.value = '旧工具提示';
}

test('URL year change updates year without const reassignment error and reloads', async () => {
  const editor = createEditor({ search: '/edit/?year=1999&level=province&province=110000' });
  editor.mounted();
  await editor.settle();
  assert.equal(editor.state.year.value, 1999);
  assert.equal(editor.state.level.value, 'province');
  assert.equal(editor.state.province.value, '110000');
  assert.equal(editor.state.features.value[0].properties.year, 1999);

  staleEditorState(editor);
  assert.equal(editor.state.selectedId.value, 'f-2000-province-110000');
  assert.equal(editor.state.dirty.value, true);
  assert.equal(editor.catalogCalls.length, 1);

  assert.equal(editor.dispatchUrlChange('?year=2000&level=province&province=110000'), 1);
  await editor.settle();

  assert.equal(editor.state.year.value, 2000);
  assert.equal(editor.state.level.value, 'province');
  assert.equal(editor.state.province.value, '110000');
  assert.equal(editor.component.helpers.getInitialExplicitYear(), 2000);
  assert.equal(editor.catalogCalls.length, 2);
  assert.equal(editor.catalogCalls.at(-1).year, 2000);
  assert.deepEqual(
    { year: editor.layerCalls.at(-1).year, level: editor.layerCalls.at(-1).level, province: editor.layerCalls.at(-1).province },
    { year: 2000, level: 'province', province: '110000' },
  );
  assert.equal(editor.state.features.value[0].properties.year, 2000);

  // Old selection, search, tools, draft fields, edits and messages are cleared.
  assert.equal(editor.state.selectedId.value, '');
  assert.equal(editor.state.search.value, '');
  assert.equal(editor.state.mode.value, 'select');
  assert.deepEqual(editor.state.line.value, []);
  assert.equal(editor.state.splitName.value, '');
  assert.equal(editor.state.splitCode.value, '');
  assert.deepEqual(editor.state.ops.value, []);
  assert.deepEqual(editor.state.redoStack.value, []);
  assert.equal(editor.state.submitDraftDirty.value, false);
  assert.equal(editor.state.notice.value, '');
  assert.equal(editor.state.error.value, '');
  assert.equal(editor.state.toolHint.value, '');
  assert.equal(editor.state.dirty.value, false);
  assert.equal(editor.currentQuery().get('year'), '2000');
});

test('URL level change updates scope, clears stale province when omitted, and reloads', async () => {
  const editor = createEditor({ search: '/edit/?year=1999&level=county&province=440000' });
  editor.mounted();
  await editor.settle();
  staleEditorState(editor);

  // County 440000 -> province "全部" (no province query) clears the old county code.
  editor.dispatchUrlChange('?year=1999&level=province');
  await editor.settle();
  assert.equal(editor.state.year.value, 1999);
  assert.equal(editor.state.level.value, 'province');
  assert.equal(editor.state.province.value, '');
  assert.equal(editor.layerCalls.at(-1).level, 'province');
  assert.equal(editor.layerCalls.at(-1).province, 'all');
  assert.equal(editor.state.selectedId.value, '');
  assert.equal(editor.state.ops.value.length, 0);
  assert.equal(editor.state.search.value, '');
  assert.equal(editor.currentQuery().get('level'), 'province');
  assert.equal(editor.currentQuery().has('province'), false);

  // Province 120000 -> prefecture without province query clears old code and loads a default.
  editor.dispatchUrlChange('?year=1999&level=province&province=120000');
  await editor.settle();
  assert.equal(editor.state.province.value, '120000');
  const layersBefore = editor.layerCalls.length;
  editor.dispatchUrlChange('?year=1999&level=prefecture');
  await editor.settle();
  assert.equal(editor.state.level.value, 'prefecture');
  assert.equal(editor.state.province.value, '110000');
  assert.equal(editor.layerCalls.length, layersBefore + 1);
  assert.equal(editor.layerCalls.at(-1).level, 'prefecture');
  assert.equal(editor.layerCalls.at(-1).province, '110000');
});

test('URL province change keeps year/level, reloads new province, and clears stale state', async () => {
  const editor = createEditor({ search: '/edit/?year=1999&level=county&province=440000' });
  editor.mounted();
  await editor.settle();
  staleEditorState(editor);

  const layersBefore = editor.layerCalls.length;
  editor.dispatchUrlChange('?year=1999&level=county&province=330000');
  await editor.settle();
  assert.equal(editor.state.year.value, 1999);
  assert.equal(editor.state.level.value, 'county');
  assert.equal(editor.state.province.value, '330000');
  assert.equal(editor.layerCalls.length, layersBefore + 1);
  assert.deepEqual(
    { year: editor.layerCalls.at(-1).year, level: editor.layerCalls.at(-1).level, province: editor.layerCalls.at(-1).province },
    { year: 1999, level: 'county', province: '330000' },
  );
  assert.equal(editor.state.selectedId.value, '');
  assert.equal(editor.state.search.value, '');
  assert.equal(editor.state.ops.value.length, 0);
  assert.equal(editor.state.line.value.length, 0);
  assert.equal(editor.state.submitDraftDirty.value, false);
  assert.equal(editor.state.error.value, '');
  assert.equal(editor.currentQuery().get('province'), '330000');

  // Province-level "all" is accepted and normalized to an empty province code.
  editor.dispatchUrlChange('?year=1999&level=province&province=all');
  await editor.settle();
  assert.equal(editor.state.level.value, 'province');
  assert.equal(editor.state.province.value, '');
  assert.equal(editor.layerCalls.at(-1).province, 'all');
  assert.equal(editor.currentQuery().has('province'), false);
});

test('malformed URL scope values are ignored without partial mutation or reload', async () => {
  const editor = createEditor({ search: '/edit/?year=1999&level=county&province=440000' });
  editor.mounted();
  await editor.settle();
  staleEditorState(editor);

  const before = {
    year: editor.state.year.value,
    level: editor.state.level.value,
    province: editor.state.province.value,
    selectedId: editor.state.selectedId.value,
    search: editor.state.search.value,
    ops: editor.state.ops.value.length,
    catalogs: editor.catalogCalls.length,
    layers: editor.layerCalls.length,
    explicitYear: editor.component.helpers.getInitialExplicitYear(),
  };
  const invalidUrls = [
    '?year=abcd&level=province&province=110000',
    '?year=1800&level=province&province=110000',
    '?year=2027&level=province&province=110000',
    '?year=&level=province&province=110000',
    '?year=2000&level=city&province=110000',
    '?year=2000&level=province&province=12345',
    '?year=2000&level=province&province=abc123',
    '?year=2000&level=bogus&province=bad',
  ];
  for (const url of invalidUrls) {
    assert.equal(editor.dispatchUrlChange(url), 1);
    await nextTick();
    assert.equal(editor.state.year.value, before.year, `year mutated by ${url}`);
    assert.equal(editor.state.level.value, before.level, `level mutated by ${url}`);
    assert.equal(editor.state.province.value, before.province, `province mutated by ${url}`);
    assert.equal(editor.state.selectedId.value, before.selectedId, `selection cleared by ${url}`);
    assert.equal(editor.state.search.value, before.search, `search cleared by ${url}`);
    assert.equal(editor.state.ops.value.length, before.ops, `edits cleared by ${url}`);
    assert.equal(editor.catalogCalls.length, before.catalogs, `catalog requested by ${url}`);
    assert.equal(editor.layerCalls.length, before.layers, `layer requested by ${url}`);
    assert.equal(editor.component.helpers.getInitialExplicitYear(), before.explicitYear, `explicit year changed by ${url}`);
  }
});

test('late response from old URL scope cannot overwrite the newer scope or old state', async () => {
  const editor = createEditor({ search: '/edit/?year=1999&level=county&province=440000' });
  editor.mounted();
  await editor.settle();

  const oldGate = deferred();
  editor.overrides.layerHook = (record) => {
    if (record.year === 2000) return oldGate.promise;
    return [featureFor(record.year, record.level, record.province)];
  };

  editor.dispatchUrlChange('?year=2000&level=county&province=440000');
  await waitFor(() => editor.layerCalls.some((call) => call.year === 2000), 'year 2000 layer start');
  const oldCall = editor.layerCalls.find((call) => call.year === 2000);
  assert.equal(oldCall.signal.aborted, false);
  assert.equal(editor.state.loading.value, true);

  // Switch again while the 2000 request is pending; the 2000 scope/state must be discarded.
  editor.overrides.layerHook = null;
  editor.dispatchUrlChange('?year=2001&level=province&province=110000');
  await editor.settle();
  const newCall = editor.layerCalls.at(-1);
  assert.deepEqual(
    { year: newCall.year, level: newCall.level, province: newCall.province },
    { year: 2001, level: 'province', province: '110000' },
  );
  assert.equal(editor.state.year.value, 2001);
  assert.equal(editor.state.level.value, 'province');
  assert.equal(editor.state.province.value, '110000');
  assert.equal(editor.state.features.value[0].properties.year, 2001);
  assert.equal(oldCall.signal.aborted, true, 'old request signal should be aborted on scope switch');
  assert.equal(editor.state.loading.value, false);
  assert.equal(editor.state.error.value, '');

  oldGate.resolve([featureFor(2000, 'county', '440000')]);
  await new Promise((resolve) => setTimeout(resolve, 10));
  await nextTick();
  assert.equal(editor.state.year.value, 2001);
  assert.equal(editor.state.level.value, 'province');
  assert.equal(editor.state.province.value, '110000');
  assert.equal(editor.state.features.value[0].properties.year, 2001);
  assert.equal(editor.state.features.value[0].properties.featureId, 'f-2001-province-110000');
  assert.equal(editor.state.loading.value, false);
  assert.equal(editor.currentQuery().get('year'), '2001');
});

test('unmount removes the URL-change listener and no later URL event triggers loading', async () => {
  const editor = createEditor({ search: '/edit/?year=1999&level=county&province=440000' });
  editor.mounted();
  await editor.settle();
  assert.equal(editor.listeners.get('ctamap:url-change').size, 1);
  const catalogsBefore = editor.catalogCalls.length;
  editor.unmounted();
  assert.equal(editor.listeners.get('ctamap:url-change').size, 0);
  assert.equal(editor.component.helpers.getDisposed(), true);
  editor.dispatchUrlChange('?year=2002&level=county&province=330000');
  await new Promise((resolve) => setTimeout(resolve, 10));
  assert.equal(editor.state.year.value, 1999);
  assert.equal(editor.state.level.value, 'county');
  assert.equal(editor.state.province.value, '440000');
  assert.equal(editor.catalogCalls.length, catalogsBefore);
});

test('initial invalid URL year still falls back to latest available and invalid level/province default', async () => {
  const editor = createEditor({ search: '/edit/?year=1800&level=bogus&province=not-a-code', yearOptions: [1999, 2002] });
  editor.mounted();
  await editor.settle();
  assert.equal(editor.state.year.value, 2002);
  assert.equal(editor.state.level.value, 'county');
  assert.equal(editor.state.province.value, '110000');
  assert.equal(editor.state.yearLookup.value, 'ok');
  assert.equal(editor.component.helpers.getInitialExplicitYear(), null);
  assert.equal(editor.catalogCalls.at(-1).year, 2002);
  assert.equal(editor.layerCalls.at(-1).year, 2002);
  assert.equal(editor.layerCalls.at(-1).level, 'county');
  assert.equal(editor.layerCalls.at(-1).province, '110000');
});
