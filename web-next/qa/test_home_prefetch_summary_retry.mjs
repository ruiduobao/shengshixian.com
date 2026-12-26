/*
 * Regression for front-fix P2: Home adjacent-year prefetch independence,
 * Home unit-summary chunk failure retry, and Atlas overviewMeta cleanup.
 * Synthetic fixtures only; no network/browser/D samples.
 * Run: node --test qa/test_home_prefetch_summary_retry.mjs
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import { resolveUnitSummaryView } from '../src/atlas/unitCategorySummary.js';

const HOME_PATH = new URL('../src/views/Home.vue', import.meta.url);
const ATLAS_PATH = new URL('../src/views/Atlas.vue', import.meta.url);

function readScript(path) {
  const source = fs.readFileSync(path, 'utf8');
  const match = source.match(/<script setup>([\s\S]*?)<\/script>/);
  assert.ok(match, `${path.pathname} missing script setup`);
  return { source, script: match[1].replace(/^import[\s\S]*?from\s+['"][^'"]+['"];?[ \t]*$/gm, '') };
}

function staticMapDoc(year) {
  return {
    year,
    outline: '',
    provinces: [{
      code: '110000', name: '合成省', path: 'M0 0L1 0L1 1Z', bbox: [0, 0, 1, 1], dots: []
    }]
  };
}

function createHome({ fetchHook = null, idleQueue = null, injectResolver = true } = {}) {
  const { source, script } = readScript(HOME_PATH);
  const scheduleIdle = (fn) => {
    if (idleQueue) idleQueue.push(fn);
    else setTimeout(fn, 0);
  };
  const ref = (value) => ({ value });
  const computed = (fn) => ({ get value() { return fn(); } });
  const lifecycle = { mounted: [], unmounted: [] };
  const host = {
    ref, computed,
    maritimePaths: () => [], maritimeSegments: [],
    ...(injectResolver ? { resolveUnitSummaryView } : {}),
    watch: () => {},
    onMounted: (fn) => lifecycle.mounted.push(fn),
    onBeforeUnmount: (fn) => lifecycle.unmounted.push(fn),
    AbortController, setTimeout, clearTimeout, console, URL, URLSearchParams,
    requestIdleCallback: scheduleIdle,
    fetchNativeLevelCounts: async (value) => ({
      ok: true, year: Number(value), rootVersion: 'a'.repeat(64),
      province: 1, prefecture: 0, county: 0, total: 1
    }),
    fetch: async (url, init = {}) => {
      if (typeof fetchHook === 'function') return await fetchHook(url, init);
      const u = new URL(url, 'http://localhost');
      const m = u.pathname.match(/^\/home\/map\/(\d{4})\.json$/);
      if (m) {
        return { ok: true, status: 200, async json() { return staticMapDoc(Number(m[1])); } };
      }
      if (u.pathname === '/api/files') {
        return {
          ok: true, status: 200,
          headers: { get: (name) => (String(name).toLowerCase() === 'x-ctamap-precision' ? 'native' : '') },
          async json() { return { precision: 'native', files: [], scope: { availableYears: [] } }; }
        };
      }
      throw new Error(`unexpected fetch ${u.pathname}`);
    }
  };
  host.__lifecycle = lifecycle;
  const context = vm.createContext(host);
  const expose = `
;globalThis.__home = {
    loadYear, retryUnitSummary, scheduleUnitSummaryIdle, scheduleHomeMapPrefetch,
    state: { year, unitSummaryView, unitSummaryState, unitSummaryResolver },
    helpers: {
      homeMapCacheKeys: () => [...homeMapCache.keys()],
      unitSummaryIdleScheduled: () => unitSummaryIdleScheduled,
      homeMapPrefetchScheduled: () => homeMapPrefetchScheduled,
    },
    mount: () => { for (const fn of __host.__lifecycle.mounted) fn(); }
  };`;
  host.__host = host;
  vm.runInContext(script + expose, context, { filename: 'Home.vue#script-setup' });
  return { api: context.__home, state: context.__home.state, source, lifecycle };
}

async function settle(ticks = 6) {
  for (let i = 0; i < ticks; i += 1) await new Promise((r) => setTimeout(r, 0));
}

test('Home adjacent-year prefetch is not blocked by queued unit-summary idle work', async () => {
  const idleQueue = [];
  const fetched = [];
  const home = createHome({
    idleQueue,
    injectResolver: false,
    fetchHook: async (url, init = {}) => {
      const u = new URL(url, 'http://localhost');
      fetched.push(u.pathname);
      const m = u.pathname.match(/^\/home\/map\/(\d{4})\.json$/);
      if (m) return { ok: true, status: 200, async json() { return staticMapDoc(Number(m[1])); } };
      if (u.pathname === '/api/files') {
        return {
          ok: true, status: 200,
          headers: { get: (name) => (String(name).toLowerCase() === 'x-ctamap-precision' ? 'native' : '') },
          async json() { return { precision: 'native', files: [], scope: { availableYears: [] } }; }
        };
      }
      throw new Error(`unexpected fetch ${u.pathname}`);
    }
  });
  home.api.mount();
  assert.equal(idleQueue.length, 1, 'unit summary idle callback queued on mount');
  assert.equal(home.api.helpers.unitSummaryIdleScheduled(), true);
  await home.api.loadYear(2026);
  assert.deepEqual(fetched.filter((p) => p.startsWith('/home/map/')), ['/home/map/2026.json', '/home/map/2026.json'], 'first paint fetches only current year');
  assert.equal(idleQueue.length, 2, 'map prefetch idle callback queued independently');
  const runPrefetch = idleQueue.pop();
  runPrefetch();
  await settle();
  assert.ok(fetched.includes('/home/map/2025.json'),
    'adjacent year 2025 prefetched while unit-summary idle work is still pending');
  assert.equal(home.api.helpers.homeMapPrefetchScheduled(), false);
  assert.deepEqual([...home.api.helpers.homeMapCacheKeys()].sort(), ['2025', '2026']);
  // Drain the summary idle callback to avoid stray timers.
  idleQueue.shift()();
  await settle();
});

test('Home dynamic unit-summary chunk failure shows unavailable copy with retry and recovers', async () => {
  const idleQueue = [];
  const home = createHome({ idleQueue, injectResolver: false });
  home.api.mount();
  assert.equal(home.state.unitSummaryView.value.state, 'loading');
  assert.equal(home.state.unitSummaryView.value.message, '统计读取中…');
  // Run the idle callback; dynamic import of a missing module rejects inside the VM.
  idleQueue.shift()();
  await settle();
  assert.equal(home.state.unitSummaryState.value, 'unavailable');
  assert.equal(home.state.unitSummaryView.value.state, 'unavailable');
  assert.equal(home.state.unitSummaryView.value.message, '统计暂不可用');
  assert.match(home.source, /统计暂不可用\s*<button[^>]*@click="retryUnitSummary"[^>]*>重试<\/button>/);

  // Retry re-enters ensureUnitSummaryModule (dynamic import) rather than being a no-op.
  assert.match(home.source, /function retryUnitSummary\(\)[\s\S]*?ensureUnitSummaryModule\(\)/);
  assert.match(home.source, /unitSummaryPromise = Promise\.race\(\[import\('\.\.\/atlas\/unitCategorySummaryHome\.js'\), timeout\]\)/);
  // Success path keeps global resolver priority and ready summary rendering.
  const recovered = createHome({ injectResolver: true });
  assert.equal(recovered.state.unitSummaryView.value.state, 'ready');
  assert.equal(recovered.state.unitSummaryView.value.summary.kind, 'whole');
  assert.equal(recovered.state.unitSummaryView.value.summary.levels.length, 3);
});

test('Atlas overviewMode dead code removed and overviewMeta cleared on native commit branches', () => {
  const { source } = readScript(ATLAS_PATH);
  assert.doesNotMatch(source, /\boverviewMode\b/);
  assert.match(source, /function clearOverviewMeta\(\)/);
  const nativeBranches = [
    /if \(allNative\) \{[\s\S]{0,120}?clearOverviewMeta\(\)/,
    /} else if \(resultIsNative\) \{[\s\S]{0,160}?clearOverviewMeta\(\)/,
    /} else if \(resultContract\.ok && \(result\.precision === 'partial' \|\| result\.precision === 'native'\)\) \{[\s\S]{0,80}?clearOverviewMeta\(\)/,
    /if \(!features\.value\.length && !nationalDense\) \{[\s\S]{0,120}?clearOverviewMeta\(\)/,
    /clearOverviewMeta\(\)\s*precision\.value = 'native'[\s\S]{0,700}?nativeFeatureIds\.value = new Set\(partial\.features\.map/,
  ];
  for (const pattern of nativeBranches) assert.match(source, pattern, `native branch missing clearOverviewMeta: ${pattern}`);
  // Locked contracts preserved.
  assert.match(source, /const NATIVE_ZOOM_THRESHOLD = 1\.25/);
  assert.match(source, /overviewMeta\.value = \{ year: y, level: lv, featureCount: features\.value\.length \}/);
});
