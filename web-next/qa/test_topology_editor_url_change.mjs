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
import { isDisplayOnlyPrefecture } from '../src/atlas/displayCarriers.js';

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
  historyState = null,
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
  const historyEntries = [{ url: initialUrl.pathname + initialUrl.search, state: historyState }];
  let historyIndex = 0;
  const historyCalls = [];
  const dispatchLog = [];
  const confirmCalls = [];
  let confirmResult = true;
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
      get state() { return historyEntries[historyIndex].state; },
      replaceState(state, _title, next) {
        const url = new URL(String(next), 'http://localhost');
        loc.pathname = url.pathname;
        loc.search = url.search;
        historyEntries[historyIndex] = { url: url.pathname + url.search, state };
        historyCalls.push({ type: 'replaceState', url: url.pathname + url.search, state });
      },
      pushState(state, _title, next) {
        const url = new URL(String(next), 'http://localhost');
        loc.pathname = url.pathname;
        loc.search = url.search;
        historyEntries.splice(historyIndex + 1);
        historyEntries.push({ url: url.pathname + url.search, state });
        historyIndex = historyEntries.length - 1;
        historyCalls.push({ type: 'pushState', url: url.pathname + url.search, state });
      },
    },
    addEventListener(type, handler) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(handler);
    },
    removeEventListener(type, handler) {
      listeners.get(type)?.delete(handler);
    },
    dispatchEvent(event) {
      dispatchLog.push(event);
      const handlers = [...(listeners.get(event.type) || [])];
      for (const handler of handlers) handler(event);
      return true;
    },
    confirm: (message) => { confirmCalls.push(message); return confirmResult; },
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
    isDisplayOnlyPrefecture,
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
        getCurrentHistoryState: () => currentHistoryState,
        getCurrentUrl: () => currentUrl,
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
    const count = (listeners.get('ctamap:url-change') || new Set()).size;
    windowMock.dispatchEvent({ type: 'ctamap:url-change' });
    return count;
  };
  const currentQuery = () => new URL(`http://localhost${loc.pathname}${loc.search}`).searchParams;
  const dispatchPopstate = (next) => {
    if (next) {
      if (next.includes('/edit/')) {
        const url = new URL(next, 'http://localhost');
        loc.pathname = url.pathname;
        loc.search = url.search;
      } else {
        loc.search = next;
      }
    }
    const handlers = [...(listeners.get('popstate') || [])];
    for (const handler of handlers) handler();
    return handlers.length;
  };
  const settle = async () => {
    await waitFor(() => !component.state.loading.value, 'editor load settle');
    await nextTick();
  };
  const addWindowListener = (type, handler) => {
    if (!listeners.has(type)) listeners.set(type, new Set());
    listeners.get(type).add(handler);
    return () => listeners.get(type)?.delete(handler);
  };
  const normalizeEntry = (entry) => {
    const url = new URL(String(entry.url), 'http://localhost');
    return { url: url.pathname + url.search, state: entry.state };
  };
  const seedHistory = ({ past = [], future = [] } = {}) => {
    const current = historyEntries[historyIndex];
    historyEntries.splice(0, historyEntries.length, ...past.map(normalizeEntry), current, ...future.map(normalizeEntry));
    historyIndex = past.length;
  };
  const travel = (delta) => {
    const targetIndex = historyIndex + delta;
    if (targetIndex < 0 || targetIndex >= historyEntries.length) throw new Error('history index out of range');
    historyIndex = targetIndex;
    const target = historyEntries[historyIndex];
    const url = new URL(target.url, 'http://localhost');
    loc.pathname = url.pathname;
    loc.search = url.search;
    const handlers = [...(listeners.get('popstate') || [])];
    for (const handler of handlers) handler({ state: target.state });
    return handlers.length;
  };
  return {
    source,
    component,
    state: component.state,
    catalogCalls,
    layerCalls,
    historyCalls,
    dispatchLog,
    confirmCalls,
    listeners,
    overrides,
    window: windowMock,
    mounted,
    unmounted,
    dispatchUrlChange,
    dispatchPopstate,
    addWindowListener,
    historyEntries: () => historyEntries.map((entry) => ({ ...entry })),
    historyIndex: () => historyIndex,
    historyCurrent: () => ({ ...historyEntries[historyIndex] }),
    seedHistory,
    travel,
    currentQuery,
    settle,
    setConfirm: (value) => { confirmResult = value; },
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

function makeDirtyDraft(editor) {
  const id = editor.state.features.value[0].properties.featureId;
  editor.component.selectFeature(id);
  editor.state.search.value = '草稿搜索';
  editor.state.mode.value = 'split';
  editor.state.line.value = [[1, 2], [3, 4]];
  editor.state.splitName.value = '未提交名称';
  editor.state.splitCode.value = 'UNSAVED';
  editor.state.ops.value.push({ op: { type: 'move' }, before: [], after: [] });
  editor.state.redoStack.value.push({ op: { type: 'insert' }, before: [], after: [] });
  editor.state.submitDraftDirty.value = true;
  editor.state.notice.value = '草稿提示';
  editor.state.error.value = '草稿错误';
  editor.state.toolHint.value = '草稿工具';
  return id;
}

function draftSnapshot(editor) {
  return {
    year: editor.state.year.value,
    level: editor.state.level.value,
    province: editor.state.province.value,
    selectedId: editor.state.selectedId.value,
    search: editor.state.search.value,
    mode: editor.state.mode.value,
    line: [...editor.state.line.value],
    splitName: editor.state.splitName.value,
    splitCode: editor.state.splitCode.value,
    ops: editor.state.ops.value.length,
    redo: editor.state.redoStack.value.length,
    submitDraftDirty: editor.state.submitDraftDirty.value,
    notice: editor.state.notice.value,
    error: editor.state.error.value,
    toolHint: editor.state.toolHint.value,
    dirty: editor.state.dirty.value,
  };
}

test('same-scope ctamap:url-change preserves dirty draft without prompt, clear, or load', async () => {
  const editor = createEditor({ search: '/edit/?year=1999&level=county&province=440000' });
  editor.mounted();
  await editor.settle();
  const id = makeDirtyDraft(editor);
  const before = draftSnapshot(editor);
  editor.setConfirm(false);
  editor.confirmCalls.length = 0;
  const catalogsBefore = editor.catalogCalls.length;
  const layersBefore = editor.layerCalls.length;
  const historyBefore = editor.historyCalls.length;

  editor.dispatchUrlChange('?year=1999&level=county&province=440000');
  await nextTick();

  assert.equal(editor.confirmCalls.length, 0, 'same scope must not prompt');
  assert.deepEqual(draftSnapshot(editor), before, 'same scope must preserve the draft');
  assert.equal(editor.catalogCalls.length, catalogsBefore);
  assert.equal(editor.layerCalls.length, layersBefore);
  assert.equal(editor.currentQuery().get('year'), '1999');
  assert.equal(editor.currentQuery().get('province'), '440000');
  assert.equal(editor.currentQuery().get('featureId'), id, 'same-scope URL must restore consistent draft URL');
  assert.equal(editor.historyCalls.length, historyBefore + 1);
  assert.equal(editor.historyCalls.at(-1).type, 'replaceState');
});

test('dirty ctamap:url-change cancel keeps draft, restores URL, and starts no request', async () => {
  const editor = createEditor({ search: '/edit/?year=1999&level=county&province=440000' });
  editor.mounted();
  await editor.settle();
  const id = makeDirtyDraft(editor);
  const before = draftSnapshot(editor);
  editor.setConfirm(false);
  editor.confirmCalls.length = 0;
  const catalogsBefore = editor.catalogCalls.length;
  const layersBefore = editor.layerCalls.length;

  editor.dispatchUrlChange('?year=2000&level=county&province=440000');
  await nextTick();
  await new Promise((resolve) => setTimeout(resolve, 10));

  assert.equal(editor.confirmCalls.length, 1);
  assert.match(editor.confirmCalls[0], /未提交|丢失/);
  assert.deepEqual(draftSnapshot(editor), before);
  assert.equal(editor.state.loading.value, false);
  assert.equal(editor.catalogCalls.length, catalogsBefore);
  assert.equal(editor.layerCalls.length, layersBefore);
  assert.equal(editor.currentQuery().get('year'), '1999');
  assert.equal(editor.currentQuery().get('level'), 'county');
  assert.equal(editor.currentQuery().get('province'), '440000');
  assert.equal(editor.currentQuery().get('featureId'), id);
  assert.equal(editor.historyCalls.at(-1).type, 'replaceState');
});

test('dirty ctamap:url-change confirm discards draft and loads incoming scope', async () => {
  const editor = createEditor({ search: '/edit/?year=1999&level=county&province=440000' });
  editor.mounted();
  await editor.settle();
  makeDirtyDraft(editor);
  editor.setConfirm(true);
  editor.confirmCalls.length = 0;
  const catalogsBefore = editor.catalogCalls.length;
  const layersBefore = editor.layerCalls.length;

  editor.dispatchUrlChange('?year=2000&level=county&province=440000');
  await editor.settle();

  assert.equal(editor.confirmCalls.length, 1);
  assert.equal(editor.state.year.value, 2000);
  assert.equal(editor.state.selectedId.value, '');
  assert.equal(editor.state.ops.value.length, 0);
  assert.deepEqual(editor.state.line.value, []);
  assert.equal(editor.state.splitName.value, '');
  assert.equal(editor.state.splitCode.value, '');
  assert.equal(editor.state.submitDraftDirty.value, false);
  assert.equal(editor.state.dirty.value, false);
  assert.equal(editor.catalogCalls.length, catalogsBefore + 1);
  assert.equal(editor.layerCalls.length, layersBefore + 1);
  assert.equal(editor.layerCalls.at(-1).year, 2000);
  assert.equal(editor.currentQuery().get('year'), '2000');
});

test('popstate same-scope keeps draft; dirty cancel restores URL; confirm reloads', async () => {
  const editor = createEditor({ search: '/edit/?year=1999&level=county&province=440000' });
  editor.mounted();
  await editor.settle();
  const id = makeDirtyDraft(editor);
  const before = draftSnapshot(editor);
  editor.setConfirm(false);
  editor.confirmCalls.length = 0;
  const reloadsBefore = editor.reloads();
  const catalogsBefore = editor.catalogCalls.length;
  const layersBefore = editor.layerCalls.length;

  editor.dispatchPopstate(editor.url());
  await nextTick();
  assert.equal(editor.confirmCalls.length, 0, 'same-scope popstate must not prompt');
  assert.equal(editor.reloads(), reloadsBefore);
  assert.deepEqual(draftSnapshot(editor), before);
  assert.equal(editor.currentQuery().get('featureId'), id);

  editor.dispatchPopstate('?year=2000&level=county&province=440000');
  await nextTick();
  await new Promise((resolve) => setTimeout(resolve, 10));
  assert.equal(editor.confirmCalls.length, 1);
  assert.equal(editor.reloads(), reloadsBefore, 'cancel must not reload');
  assert.deepEqual(draftSnapshot(editor), before);
  assert.equal(editor.catalogCalls.length, catalogsBefore);
  assert.equal(editor.layerCalls.length, layersBefore);
  assert.equal(editor.currentQuery().get('year'), '1999');
  assert.equal(editor.currentQuery().get('province'), '440000');
  assert.equal(editor.currentQuery().get('featureId'), id);
  assert.equal(editor.historyCalls.at(-1).type, 'pushState');
  assert.match(editor.historyCalls.at(-1).url, /year=1999/);

  const confirmed = createEditor({ search: '/edit/?year=1999&level=county&province=440000' });
  confirmed.mounted();
  await confirmed.settle();
  makeDirtyDraft(confirmed);
  confirmed.setConfirm(true);
  confirmed.confirmCalls.length = 0;
  const confirmedReloads = confirmed.reloads();
  confirmed.dispatchPopstate('?year=2000&level=county&province=440000');
  assert.equal(confirmed.confirmCalls.length, 1);
  assert.equal(confirmed.reloads(), confirmedReloads + 1);
  assert.equal(confirmed.state.ops.value.length, 0);
  assert.deepEqual(confirmed.state.line.value, []);
  assert.equal(confirmed.state.splitName.value, '');
  assert.equal(confirmed.state.splitCode.value, '');
});

test('dirty URL change during in-flight load: cancel keeps draft and request, confirm aborts and loads new scope', async () => {
  const editor = createEditor({ search: '/edit/?year=1999&level=county&province=440000' });
  editor.mounted();
  await editor.settle();
  const gate = deferred();
  const layersBefore = editor.layerCalls.length;
  editor.overrides.layerHook = (record) => record.year === 1999
    ? gate.promise
    : [featureFor(record.year, record.level, record.province)];
  const oldLoad = editor.component.load();
  await waitFor(() => editor.state.loading.value && editor.layerCalls.length > layersBefore, 'in-flight load started');
  const inflight = editor.layerCalls.at(-1);
  assert.equal(inflight.signal.aborted, false);

  editor.state.selectedId.value = 'f-1999-county-440000';
  editor.state.mode.value = 'split';
  editor.state.line.value = [[1, 2], [3, 4]];
  editor.state.splitName.value = '加载中名称';
  editor.state.splitCode.value = 'LOADING';
  editor.state.ops.value.push({ op: { type: 'move' }, before: [], after: [] });
  editor.state.submitDraftDirty.value = true;
  editor.setConfirm(false);
  editor.confirmCalls.length = 0;
  const catalogsBefore = editor.catalogCalls.length;
  const layersBeforeUrl = editor.layerCalls.length;
  const before = draftSnapshot(editor);

  editor.dispatchUrlChange('?year=2000&level=county&province=440000');
  await nextTick();
  await new Promise((resolve) => setTimeout(resolve, 10));

  assert.equal(editor.confirmCalls.length, 1);
  assert.equal(editor.state.loading.value, true, 'cancel must leave in-flight loading untouched');
  assert.equal(editor.state.year.value, 1999);
  assert.deepEqual(draftSnapshot(editor), before);
  assert.equal(inflight.signal.aborted, false, 'cancel must not abort in-flight request');
  assert.equal(editor.catalogCalls.length, catalogsBefore);
  assert.equal(editor.layerCalls.length, layersBeforeUrl);
  assert.equal(editor.currentQuery().get('year'), '1999');

  gate.resolve([featureFor(1999, 'county', '440000')]);
  await oldLoad;
  await editor.settle();

  const confirmed = createEditor({ search: '/edit/?year=1999&level=county&province=440000' });
  confirmed.mounted();
  await confirmed.settle();
  const gate2 = deferred();
  const beforeLayers = confirmed.layerCalls.length;
  confirmed.overrides.layerHook = (record) => record.year === 1999
    ? gate2.promise
    : [featureFor(record.year, record.level, record.province)];
  const pending = confirmed.component.load();
  await waitFor(() => confirmed.state.loading.value && confirmed.layerCalls.length > beforeLayers, 'confirmed in-flight load started');
  const oldInflight = confirmed.layerCalls.at(-1);
  confirmed.state.ops.value.push({ op: { type: 'move' }, before: [], after: [] });
  confirmed.state.line.value = [[1, 2], [3, 4]];
  confirmed.state.splitName.value = '待确认丢弃';
  confirmed.setConfirm(true);
  confirmed.confirmCalls.length = 0;

  confirmed.dispatchUrlChange('?year=2000&level=county&province=440000');
  await confirmed.settle();

  assert.equal(confirmed.confirmCalls.length, 1);
  assert.equal(oldInflight.signal.aborted, true, 'confirm must abort the in-flight request');
  assert.equal(confirmed.state.year.value, 2000);
  assert.equal(confirmed.state.features.value[0].properties.year, 2000);
  assert.equal(confirmed.state.ops.value.length, 0);
  assert.deepEqual(confirmed.state.line.value, []);
  assert.equal(confirmed.state.splitName.value, '');
  assert.equal(confirmed.layerCalls.at(-1).year, 2000);
  assert.equal(confirmed.catalogCalls.at(-1).year, 2000);
  assert.equal(confirmed.state.loading.value, false);

  gate2.resolve([featureFor(1999, 'county', '440000')]);
  await pending.catch(() => {});
});

test('URL sync emits ctamap:url-change when editor writes a changed URL and stays quiet when unchanged', async () => {
  const editor = createEditor({ search: '/edit/?year=1999&level=county&province=440000' });
  editor.mounted();
  await editor.settle();
  editor.dispatchLog.length = 0;
  const catalogsBefore = editor.catalogCalls.length;
  const layersBefore = editor.layerCalls.length;

  editor.component.selectFeature(editor.state.features.value[0].properties.featureId);
  await nextTick();
  assert.equal(editor.currentQuery().get('featureId'), editor.state.selectedId.value);
  const events = editor.dispatchLog.filter((event) => event.type === 'ctamap:url-change');
  assert.equal(events.length, 1, 'changed URL must notify listeners');
  assert.equal(editor.catalogCalls.length, catalogsBefore, 'own notification must not trigger a reload');
  assert.equal(editor.layerCalls.length, layersBefore);

  editor.dispatchLog.length = 0;
  await editor.component.load();
  await editor.settle();
  assert.equal(editor.dispatchLog.filter((event) => event.type === 'ctamap:url-change').length, 0,
    'unchanged URL must not notify listeners');
});

test('dirty external URL change cancel restores draft URL and notifies listeners', async () => {
  const editor = createEditor({ search: '/edit/?year=1999&level=county&province=440000' });
  editor.mounted();
  await editor.settle();
  const id = makeDirtyDraft(editor);
  await nextTick();
  editor.setConfirm(false);
  editor.dispatchLog.length = 0;
  const beforeUrl = editor.url();
  const catalogsBefore = editor.catalogCalls.length;

  editor.dispatchUrlChange('?year=2000&level=county&province=440000');
  await nextTick();
  assert.equal(editor.state.year.value, 1999);
  assert.equal(editor.currentQuery().get('featureId'), id);
  assert.equal(editor.url(), beforeUrl);
  assert.equal(editor.catalogCalls.length, catalogsBefore);
  const events = editor.dispatchLog.filter((event) => event.type === 'ctamap:url-change');
  assert.equal(events.length, 2, 'incoming notification plus restore notification');
});

test('non-empty history.state is preserved across sync and notification carries current entry state', async () => {
  const draftState = { tag: 'draft-A', nested: { n: 1 } };
  const editor = createEditor({ search: '/edit/?year=1999&level=county&province=440000', historyState: draftState });
  editor.mounted();
  await editor.settle();
  assert.deepEqual(editor.historyEntries(), [{ url: '/edit/?year=1999&level=county&province=440000', state: draftState }]);
  assert.equal(editor.historyIndex(), 0);
  assert.deepEqual(editor.component.helpers.getCurrentHistoryState(), draftState);
  assert.deepEqual(editor.historyCurrent().state, draftState);

  editor.dispatchLog.length = 0;
  const seen = [];
  editor.addWindowListener('ctamap:url-change', () => {
    seen.push({ url: editor.url(), state: editor.historyCurrent().state });
  });
  const id = editor.state.features.value[0].properties.featureId;
  editor.component.selectFeature(id);
  await nextTick();
  assert.equal(seen.length, 1);
  assert.equal(new URL(seen[0].url).searchParams.get('featureId'), id);
  assert.deepEqual(seen[0].state, draftState);
  assert.equal(editor.historyEntries().length, 1);
  assert.deepEqual(editor.historyCurrent().state, draftState);
  assert.equal(editor.historyCalls.at(-1).type, 'replaceState');
  assert.deepEqual(editor.historyCalls.at(-1).state, draftState);
  assert.deepEqual(editor.component.helpers.getCurrentHistoryState(), draftState);
});

test('dirty popstate different-scope cancel preserves target state and copies draft state into new entry', async () => {
  const draftState = { tag: 'draft-A' };
  const targetState = { tag: 'target-B' };
  const editor = createEditor({ search: '/edit/?year=1999&level=county&province=440000', historyState: draftState });
  editor.mounted();
  await editor.settle();
  makeDirtyDraft(editor);
  await nextTick();
  editor.seedHistory({ past: [{ url: '/edit/?year=2000&level=county&province=440000', state: targetState }] });
  assert.equal(editor.historyIndex(), 1);
  const draftUrl = editor.url();
  const draftPath = new URL(draftUrl).pathname + new URL(draftUrl).search;
  editor.setConfirm(false);
  editor.confirmCalls.length = 0;
  editor.dispatchLog.length = 0;
  editor.historyCalls.length = 0;
  const catalogs = editor.catalogCalls.length;
  const layers = editor.layerCalls.length;
  const reloads = editor.reloads();
  const events = [];
  editor.addWindowListener('ctamap:url-change', () => {
    events.push({ url: editor.url(), state: editor.historyCurrent().state });
  });

  assert.equal(editor.travel(-1), 1);
  await nextTick();
  await new Promise((resolve) => setTimeout(resolve, 10));

  assert.equal(editor.confirmCalls.length, 1);
  assert.equal(editor.state.year.value, 1999);
  assert.equal(editor.url(), draftUrl);
  assert.equal(editor.historyIndex(), 1);
  assert.equal(editor.historyEntries().length, 2);
  assert.equal(editor.historyEntries()[0].url, '/edit/?year=2000&level=county&province=440000');
  assert.deepEqual(editor.historyEntries()[0].state, targetState, 'target jump entry state untouched');
  assert.equal(editor.historyEntries()[1].url, draftPath);
  assert.deepEqual(editor.historyEntries()[1].state, draftState, 'new restored entry gets old draft state');
  assert.deepEqual(editor.component.helpers.getCurrentHistoryState(), draftState);
  assert.equal(editor.historyCalls.length, 1);
  assert.equal(editor.historyCalls[0].type, 'pushState');
  assert.deepEqual(editor.historyCalls[0].state, draftState);
  assert.equal(events.length, 1);
  assert.equal(events[0].url, draftUrl);
  assert.deepEqual(events[0].state, draftState);
  assert.equal(editor.catalogCalls.length, catalogs);
  assert.equal(editor.layerCalls.length, layers);
  assert.equal(editor.reloads(), reloads);
});

test('same-scope popstate preserves target entry state; unchanged-URL popstate follows target state without rewrite', async () => {
  const draftState = { tag: 'draft-A' };
  const targetState = { tag: 'same-scope-B' };
  const editor = createEditor({ search: '/edit/?year=1999&level=county&province=440000', historyState: draftState });
  editor.mounted();
  await editor.settle();
  const id = makeDirtyDraft(editor);
  await nextTick();
  const draftUrl = editor.url();
  const draftPath = new URL(draftUrl).pathname + new URL(draftUrl).search;
  editor.seedHistory({ past: [{ url: '/edit/?year=1999&level=county&province=440000&featureId=other', state: targetState }] });
  editor.setConfirm(false);
  editor.confirmCalls.length = 0;
  editor.dispatchLog.length = 0;
  editor.historyCalls.length = 0;
  const events = [];
  editor.addWindowListener('ctamap:url-change', () => {
    events.push({ url: editor.url(), state: editor.historyCurrent().state });
  });

  editor.travel(-1);
  await nextTick();
  assert.equal(editor.confirmCalls.length, 0, 'same-scope popstate must not prompt');
  assert.equal(editor.url(), draftUrl);
  assert.equal(editor.historyEntries().length, 2);
  assert.equal(editor.historyIndex(), 0);
  assert.equal(editor.historyEntries()[0].url, draftPath);
  assert.deepEqual(editor.historyEntries()[0].state, targetState, 'target entry state must not be overwritten');
  assert.equal(editor.historyCalls.length, 1);
  assert.equal(editor.historyCalls[0].type, 'replaceState');
  assert.deepEqual(editor.historyCalls[0].state, targetState);
  assert.deepEqual(editor.component.helpers.getCurrentHistoryState(), targetState, 'state pointer follows current target entry');
  assert.equal(events.length, 1);
  assert.equal(events[0].url, draftUrl);
  assert.deepEqual(events[0].state, targetState);
  assert.equal(editor.currentQuery().get('featureId'), id);

  const callsBefore = editor.historyCalls.length;
  editor.dispatchLog.length = 0;
  events.length = 0;
  editor.travel(1);
  await nextTick();
  assert.equal(editor.url(), draftUrl);
  assert.equal(editor.historyIndex(), 1);
  assert.equal(editor.historyCalls.length, callsBefore, 'unchanged URL must not write history');
  assert.equal(events.length, 0, 'unchanged URL must not re-notify listeners');
  assert.deepEqual(editor.historyCurrent().state, draftState);
  assert.deepEqual(editor.component.helpers.getCurrentHistoryState(), draftState, 'state pointer follows unchanged-URL target entry');
});

test('external same-URL ctamap:url-change updates state pointer without re-notify, reload, or request', async () => {
  const draftState = { tag: 'draft-A' };
  const updatedState = { tag: 'external-same-url-B' };
  const editor = createEditor({ search: '/edit/?year=1999&level=county&province=440000', historyState: draftState });
  editor.mounted();
  await editor.settle();
  makeDirtyDraft(editor);
  await nextTick();
  const draftUrl = editor.url();
  editor.setConfirm(false);
  editor.confirmCalls.length = 0;
  editor.window.history.replaceState(updatedState, '', editor.url());
  editor.historyCalls.length = 0;
  editor.dispatchLog.length = 0;
  const events = [];
  editor.addWindowListener('ctamap:url-change', () => {
    events.push({ url: editor.url(), state: editor.historyCurrent().state });
  });
  const catalogs = editor.catalogCalls.length;
  const layers = editor.layerCalls.length;
  const reloads = editor.reloads();

  editor.window.dispatchEvent({ type: 'ctamap:url-change' });
  await nextTick();

  assert.equal(editor.confirmCalls.length, 0, 'unchanged URL must not prompt');
  assert.equal(editor.url(), draftUrl);
  assert.equal(editor.historyCalls.length, 0, 'unchanged URL must not rewrite history');
  assert.equal(events.length, 1, 'external listener called once, no self re-notify');
  assert.equal(events[0].url, draftUrl);
  assert.deepEqual(events[0].state, updatedState);
  assert.deepEqual(editor.historyCurrent().state, updatedState);
  assert.deepEqual(editor.component.helpers.getCurrentHistoryState(), updatedState);
  assert.equal(editor.catalogCalls.length, catalogs);
  assert.equal(editor.layerCalls.length, layers);
  assert.equal(editor.reloads(), reloads);
});

test('popstate cancel notifies other components once with restored URL/state; App-like popstate flow has no recursion or reload', async () => {
  const draftState = { tag: 'draft-A' };
  const targetState = { tag: 'target-B' };
  const editor = createEditor({ search: '/edit/?year=1999&level=county&province=440000', historyState: draftState });
  const popstateSeen = [];
  const appEvents = [];
  let loginHref = null;
  let pathVersion = 0;
  editor.addWindowListener('popstate', () => {
    popstateSeen.push(editor.url());
    pathVersion += 1;
  });
  editor.addWindowListener('ctamap:url-change', () => {
    const url = editor.url();
    appEvents.push({ url, state: editor.historyCurrent().state });
    loginHref = url;
    pathVersion += 1;
  });
  editor.mounted();
  await editor.settle();
  makeDirtyDraft(editor);
  await nextTick();
  const draftUrl = editor.url();
  loginHref = draftUrl;
  editor.setConfirm(false);
  editor.confirmCalls.length = 0;
  editor.seedHistory({ past: [{ url: '/edit/?year=2000&level=county&province=440000', state: targetState }] });
  popstateSeen.length = 0;
  appEvents.length = 0;
  pathVersion = 0;
  editor.dispatchLog.length = 0;
  editor.historyCalls.length = 0;
  const catalogs = editor.catalogCalls.length;
  const layers = editor.layerCalls.length;
  const reloads = editor.reloads();

  editor.travel(-1);
  await nextTick();
  await new Promise((resolve) => setTimeout(resolve, 10));

  assert.equal(popstateSeen.length, 1);
  assert.equal(popstateSeen[0], 'http://localhost/edit/?year=2000&level=county&province=440000', 'App sees incoming popstate URL first');
  assert.equal(editor.confirmCalls.length, 1);
  assert.equal(appEvents.length, 1, 'restore notification delivered exactly once');
  assert.equal(appEvents[0].url, draftUrl);
  assert.deepEqual(appEvents[0].state, draftState);
  assert.equal(loginHref, draftUrl);
  assert.equal(pathVersion, 2, 'one popstate version bump plus one url-change notification');
  assert.equal(editor.dispatchLog.length, 1);
  assert.equal(editor.historyCalls.length, 1);
  assert.equal(editor.historyCalls[0].type, 'pushState');
  assert.deepEqual(editor.historyEntries()[0].state, targetState);
  assert.deepEqual(editor.historyEntries()[1].state, draftState);
  assert.equal(editor.reloads(), reloads);
  assert.equal(editor.catalogCalls.length, catalogs);
  assert.equal(editor.layerCalls.length, layers);
  assert.deepEqual(editor.component.helpers.getCurrentHistoryState(), draftState);
});

test('accepted external new-entry scope change preserves the new entry state and pointer', async () => {
  const draftState = { tag: 'draft-A' };
  const newState = { tag: 'new-scope-B' };
  const editor = createEditor({ search: '/edit/?year=1999&level=county&province=440000', historyState: draftState });
  editor.mounted();
  await editor.settle();
  editor.window.history.pushState(newState, '', '/edit/?year=2000&level=county&province=440000');
  editor.historyCalls.length = 0;
  editor.window.dispatchEvent({ type: 'ctamap:url-change' });
  await editor.settle();

  assert.equal(editor.state.year.value, 2000);
  assert.equal(editor.historyEntries().length, 2);
  assert.equal(editor.historyIndex(), 1);
  assert.equal(editor.historyEntries()[0].state, draftState);
  assert.deepEqual(editor.historyEntries()[1].state, newState, 'accepted new entry keeps its own state');
  assert.deepEqual(editor.component.helpers.getCurrentHistoryState(), newState);
  assert.deepEqual(editor.historyCurrent().state, newState);
  assert.equal(editor.state.loading.value, false);
});

test('dirty external same-scope pushState keeps pushed state and notifies App-like listeners after restore', async () => {
  const draftState = { tag: 'draft-A' };
  const pushedState = { tag: 'pushed-B' };
  const editor = createEditor({ search: '/edit/?year=1999&level=county&province=440000', historyState: draftState });
  const events = [];
  editor.addWindowListener('ctamap:url-change', () => {
    events.push({ url: editor.url(), state: editor.historyCurrent().state });
  });
  editor.mounted();
  await editor.settle();
  makeDirtyDraft(editor);
  await nextTick();
  const draftUrl = editor.url();
  const incomingUrl = 'http://localhost/edit/?year=1999&level=county&province=440000&featureId=other';
  editor.setConfirm(false);
  editor.confirmCalls.length = 0;
  editor.window.history.pushState(pushedState, '', '/edit/?year=1999&level=county&province=440000&featureId=other');
  editor.historyCalls.length = 0;
  editor.dispatchLog.length = 0;
  events.length = 0;
  const catalogs = editor.catalogCalls.length;
  const layers = editor.layerCalls.length;
  const reloads = editor.reloads();

  editor.window.dispatchEvent({ type: 'ctamap:url-change' });
  await nextTick();

  assert.equal(editor.confirmCalls.length, 0, 'same-scope external event must not prompt');
  assert.equal(editor.url(), draftUrl);
  assert.equal(editor.historyEntries().length, 2);
  assert.equal(editor.historyIndex(), 1);
  assert.equal(editor.historyEntries()[0].state, draftState);
  assert.deepEqual(editor.historyEntries()[1].state, pushedState, 'new pushed entry state must not be overwritten');
  assert.equal(editor.historyCalls.length, 1);
  assert.equal(editor.historyCalls[0].type, 'replaceState');
  assert.deepEqual(editor.historyCalls[0].state, pushedState);
  assert.deepEqual(editor.component.helpers.getCurrentHistoryState(), pushedState);
  assert.equal(events.length, 2, 'incoming event plus restore notification');
  assert.equal(events[0].url, incomingUrl);
  assert.deepEqual(events[0].state, pushedState);
  assert.equal(events[1].url, draftUrl);
  assert.deepEqual(events[1].state, pushedState);
  assert.equal(editor.catalogCalls.length, catalogs);
  assert.equal(editor.layerCalls.length, layers);
  assert.equal(editor.reloads(), reloads);
});

test('dirty external different-scope replaceState cancel preserves current entry state and notifies listeners once', async () => {
  const draftState = { tag: 'draft-A' };
  const externalState = { tag: 'external-B' };
  const editor = createEditor({ search: '/edit/?year=1999&level=county&province=440000', historyState: draftState });
  const events = [];
  editor.addWindowListener('ctamap:url-change', () => {
    events.push({ url: editor.url(), state: editor.historyCurrent().state });
  });
  editor.mounted();
  await editor.settle();
  makeDirtyDraft(editor);
  await nextTick();
  const draftUrl = editor.url();
  const incomingUrl = 'http://localhost/edit/?year=2000&level=county&province=440000';
  editor.setConfirm(false);
  editor.confirmCalls.length = 0;
  editor.window.history.replaceState(externalState, '', '/edit/?year=2000&level=county&province=440000');
  editor.historyCalls.length = 0;
  editor.dispatchLog.length = 0;
  events.length = 0;
  const catalogs = editor.catalogCalls.length;
  const layers = editor.layerCalls.length;
  const reloads = editor.reloads();

  editor.window.dispatchEvent({ type: 'ctamap:url-change' });
  await nextTick();
  await new Promise((resolve) => setTimeout(resolve, 10));

  assert.equal(editor.confirmCalls.length, 1);
  assert.equal(editor.state.year.value, 1999);
  assert.equal(editor.url(), draftUrl);
  assert.equal(editor.historyEntries().length, 1);
  assert.equal(editor.historyIndex(), 0);
  assert.deepEqual(editor.historyEntries()[0].state, externalState, 'current entry state must be preserved on URL restore');
  assert.equal(editor.historyCalls.length, 1);
  assert.equal(editor.historyCalls[0].type, 'replaceState');
  assert.deepEqual(editor.historyCalls[0].state, externalState);
  assert.deepEqual(editor.component.helpers.getCurrentHistoryState(), externalState);
  assert.equal(events.length, 2, 'incoming event plus restore notification');
  assert.equal(events[0].url, incomingUrl);
  assert.deepEqual(events[0].state, externalState);
  assert.equal(events[1].url, draftUrl);
  assert.deepEqual(events[1].state, externalState);
  assert.equal(editor.catalogCalls.length, catalogs);
  assert.equal(editor.layerCalls.length, layers);
  assert.equal(editor.reloads(), reloads);
});

test('accepted external new entry updates current state pointer before pending/failed load finishes', async () => {
  const draftState = { tag: 'draft-A' };
  const newState = { tag: 'new-scope-B' };
  const editor = createEditor({ search: '/edit/?year=1999&level=county&province=440000', historyState: draftState });
  editor.mounted();
  await editor.settle();
  const gate = deferred();
  editor.window.history.pushState(newState, '', '/edit/?year=2000&level=county&province=440000');
  editor.overrides.catalogHook = () => gate.promise;
  editor.window.dispatchEvent({ type: 'ctamap:url-change' });
  await waitFor(() => editor.state.loading.value === true, 'accepted load pending');

  assert.equal(editor.state.year.value, 2000);
  assert.equal(editor.historyCurrent().url, '/edit/?year=2000&level=county&province=440000');
  assert.deepEqual(editor.historyCurrent().state, newState);
  assert.deepEqual(editor.component.helpers.getCurrentHistoryState(), newState);
  assert.equal(editor.component.helpers.getCurrentUrl(), 'http://localhost/edit/?year=2000&level=county&province=440000');

  gate.reject(new Error('network down'));
  await editor.settle();
  assert.equal(editor.state.error.value, 'network down');
  assert.equal(editor.state.loading.value, false);
  assert.deepEqual(editor.historyCurrent().state, newState, 'failed load must not lose new entry state pointer');
  assert.deepEqual(editor.component.helpers.getCurrentHistoryState(), newState);
});
