/*
 * Home / Downloads timeout + retry regressions (synthetic fixtures only).
 * Run: node --test qa/test_web_timeout_retry.mjs
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';
import { maritimePaths, maritimeSegments } from '../src/atlas/maritime.js';
import { resolveUnitSummaryView } from '../src/atlas/unitCategorySummary.js';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const read = (rel) => fs.readFileSync(new URL(rel, import.meta.url), 'utf8');

function waitFor(predicate, label = 'condition', timeoutMs = 1200) {
  return new Promise((resolve, reject) => {
    const deadline = Date.now() + timeoutMs;
    const tick = () => {
      if (predicate()) return resolve();
      if (Date.now() > deadline) return reject(new Error(`timeout waiting for ${label}`));
      setTimeout(tick, 2);
    };
    tick();
  });
}

function hangingFetch(onSignal) {
  return (_url, init = {}) => new Promise((_resolve, reject) => {
    if (init.signal?.aborted) {
      reject(Object.assign(new Error('aborted'), { name: 'AbortError', aborted: true }));
      return;
    }
    if (typeof onSignal === 'function') onSignal(init.signal);
    init.signal?.addEventListener('abort', () => {
      reject(Object.assign(new Error('aborted'), { name: 'AbortError', aborted: true }));
    }, { once: true });
  });
}

function createHome({ countsHook = null, fetchHook = null } = {}) {
  const source = read('../src/views/Home.vue');
  const scriptMatch = source.match(/<script setup>([\s\S]*?)<\/script>/);
  if (!scriptMatch) throw new Error('Home.vue missing script setup');
  const script = scriptMatch[1].replace(/^import[\s\S]*?from\s+['"][^'"]+['"];?[ \t]*$/gm, '');
  const ref = (value) => ({ value });
  const computed = (fn) => ({ get value() { return fn(); } });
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
      if (typeof countsHook === 'function') return await countsHook(Number(value), signal);
      return { ok: true, year: Number(value), rootVersion: 'a'.repeat(64), province: 1, prefecture: 0, county: 0, total: 1 };
    },
    fetch: async (url, init = {}) => {
      if (typeof fetchHook === 'function') return await fetchHook(url, init);
      const u = new URL(url, 'http://localhost');
      if (u.pathname === '/api/files') {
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
        return {
          ok: true,
          async json() {
            return { type: 'FeatureCollection', features: [] };
          },
        };
      }
      throw new Error(`unexpected fetch ${u.pathname}`);
    },
  };
  host.__lifecycle = lifecycle;
  const context = vm.createContext(host);
  const expose = `\n;globalThis.__home = {
    loadYear, loadDownloadContract,
    unmount: () => { for (const fn of __lifecycle.unmounted) fn() },
    state: { year, format, stats, statsLoading, statsError, loading, error, features, count,
      downloadState, downloadInfo, downloadError, downloadYears, downloadYearAvailable,
      currentDownloadFile, currentFormatMeta, downloadUrl, downloadStatusText }
  };`;
  vm.runInContext(script + expose, context, { filename: 'Home.vue#script-setup' });
  return { api: context.__home, state: context.__home.state, source };
}

function createDownloads({ fetchHook = null } = {}) {
  const source = read('../src/views/Downloads.vue');
  const scriptMatch = source.match(/<script setup>([\s\S]*?)<\/script>/);
  if (!scriptMatch) throw new Error('Downloads.vue missing script setup');
  const script = scriptMatch[1].replace(/^import[\s\S]*?from\s+['"][^'"]+['"];?[ \t]*$/gm, '');
  const ref = (value) => ({ value });
  const computed = (fn) => ({ get value() { return fn(); } });
  const lifecycle = { mounted: [], unmounted: [] };
  const loc = { pathname: '/download', search: '', href: 'http://localhost/download' };
  const windowMock = {
    location: {
      get pathname() { return loc.pathname; },
      get search() { return loc.search; },
      get href() { return loc.href; },
    },
    history: { replaceState(_state, _title, url) { loc.href = String(url); } },
    addEventListener() {},
    removeEventListener() {},
  };
  const host = {
    ref, computed,
    watch: () => {},
    onMounted: (fn) => lifecycle.mounted.push(fn),
    onUnmounted: (fn) => lifecycle.unmounted.push(fn),
    AbortController,
    setTimeout, clearTimeout, console, URL, URLSearchParams,
    window: windowMock,
    fetch: async (url, init = {}) => {
      if (typeof fetchHook === 'function') return await fetchHook(url, init);
      throw new Error(`unexpected fetch ${url}`);
    },
  };
  host.__lifecycle = lifecycle;
  const context = vm.createContext(host);
  const expose = `\n;globalThis.__downloads = {
    loadFiles, loadFullList, loadYearMeta, selectYear, calculateSelectedSize, fetchFilesList, normalizeFile, sizeText, unmount: () => { for (const fn of __lifecycle.unmounted) fn() },
    state: { years, files, loading, error, selectedYear, selectedFormat, selectedLayer,
      selectionState, selectionError, fullListState, fullListError, manifestPrecision, sortedFiles,
      selectedFile, activeFile, yearOptions, formatLabel, segments }
  };`;
  vm.runInContext(script + expose, context, { filename: 'Downloads.vue#script-setup' });
  return { api: context.__downloads, state: context.__downloads.state, source };
}

test('Home features request times out via AbortSignal and shows friendly retryable error', async () => {
  let aborted = false;
  let started = false;
  const home = createHome({
    fetchHook: (_url, init) => {
      started = true;
      return hangingFetch((signal) => { signal?.addEventListener('abort', () => { aborted = true; }, { once: true }); })(_url, init);
    },
  });
  await home.api.loadYear(1999, 30);
  await waitFor(() => !home.state.loading.value && started, 'Home timeout settle');
  assert.equal(aborted, true, 'features request signal must be aborted on timeout');
  assert.equal(home.state.loading.value, false);
  assert.equal(home.state.error.value, '地图暂时无法加载，请稍后重试。');
  assert.doesNotMatch(home.state.error.value, /请检查数据服务|加载超时|HTTP/);
  assert.doesNotMatch(home.source, /请检查数据服务后重试|\$\{e\.message\}/);
  assert.equal(home.state.features.value.length, 0);
  assert.equal(home.api.unmount(), undefined);
});

test('Home features normal failure and manual cancel semantics remain unchanged', async () => {
  const failed = createHome({
    fetchHook: async (url) => {
      if (String(url).includes('/api/features')) {
        return { ok: false, status: 503, async json() { return {}; } };
      }
      throw new Error('unexpected');
    },
  });
  await failed.api.loadYear(1999, 200);
  await waitFor(() => !failed.state.loading.value, 'Home 503 settle');
  assert.equal(failed.state.error.value, '地图暂时无法加载，请稍后重试。');
  assert.doesNotMatch(failed.state.error.value, /HTTP 503|数据服务|地图数据加载失败/);

  // Explicit unmount abort must not surface as a timeout error.
  const cancelled = createHome({
    fetchHook: (_url, init) => hangingFetch()(_url, init),
  });
  const pending = cancelled.api.loadYear(1999, 500);
  cancelled.api.unmount();
  await pending;
  assert.equal(cancelled.state.error.value, '', 'unmount abort must not write timeout error');
});

test('Home /api/files timeout aborts request and shows retryable error', async () => {
  let aborted = false;
  const home = createHome({
    fetchHook: async (url, init) => {
      if (String(url).includes('/api/files')) {
        return new Promise((_resolve, reject) => {
          init.signal?.addEventListener('abort', () => {
            aborted = true;
            reject(Object.assign(new Error('aborted'), { name: 'AbortError', aborted: true }));
          }, { once: true });
        });
      }
      return { ok: true, async json() { return { type: 'FeatureCollection', features: [] }; } };
    },
  });
  await home.api.loadDownloadContract(30);
  await waitFor(() => home.state.downloadState.value === 'error', 'Home files timeout');
  assert.equal(aborted, true);
  assert.match(home.state.downloadError.value, /读取超时/);
  assert.match(home.state.downloadStatusText.value, /读取超时/);
  assert.equal(home.state.downloadUrl.value, '');
  assert.match(home.source, /v-if="downloadState === 'error'" type="button" class="download-retry" @click="loadDownloadContract\(\)">重试</);
});

test('Home download contract retry succeeds after failure', async () => {
  let mode = 'fail';
  const home = createHome({
    fetchHook: async (url) => {
      const u = new URL(url, 'http://localhost');
      if (u.pathname !== '/api/files') throw new Error('unexpected');
      if (mode === 'fail') return { ok: false, status: 503, async json() { return { error: '下载服务暂不可用' }; } };
      return {
        ok: true,
        headers: { get: (name) => (String(name).toLowerCase() === 'x-ctamap-precision' ? 'native' : '') },
        async json() {
          return {
            precision: 'native',
            files: [{ year: 1999, bytes: 10, url: '/api/download?year=1999', formats: { shp: { size: 1 } } }],
            scope: { availableYears: [1999] },
          };
        },
      };
    },
  });
  await home.api.loadDownloadContract();
  assert.equal(home.state.downloadState.value, 'error');
  assert.match(home.state.downloadStatusText.value, /暂不可用/);
  mode = 'ok';
  await home.api.loadDownloadContract();
  assert.equal(home.state.downloadState.value, 'ready');
  home.state.year.value = 1999;
  assert.equal(home.state.downloadUrl.value, '/api/download?year=1999&format=gpkg');
});

test('Downloads fetchFilesList times out and preserves 503 / non-native semantics', async () => {
  let aborted = false;
  const dl = createDownloads({
    fetchHook: (_url, init) => hangingFetch((signal) => {
      signal?.addEventListener('abort', () => { aborted = true; }, { once: true });
    })(_url, init),
  });
  await assert.rejects(
    () => dl.api.fetchFilesList(null, { timeoutMs: 30 }),
    (err) => err && err.code === 'timeout' && /下载清单读取超时/.test(err.message),
  );
  assert.equal(aborted, true);

  const dl503 = createDownloads({
    fetchHook: async () => ({
      ok: false,
      status: 503,
      headers: new Headers(),
      async json() { return { error: '下载服务暂不可用' }; },
    }),
  });
  await assert.rejects(
    () => dl503.api.fetchFilesList(null),
    (err) => err && err.message === '下载服务暂不可用，请稍后重试。' && !/HTTP|503|\/api\//.test(err.message),
  );

  const dlNonNative = createDownloads({
    fetchHook: async () => ({
      ok: true,
      status: 200,
      headers: new Headers(),
      async json() { return { files: [{ year: 1999, formats: {} }] }; },
    }),
  });
  const listing = await dlNonNative.api.fetchFilesList(null);
  assert.equal(listing.listingPrecision, '');
  assert.equal(listing.entries.length, 0);
});

test('Downloads loadFiles timeout lands in existing error UI and retry clears it', async () => {
  let mode = 'hang';
  const dl = createDownloads({
    fetchHook: async (_url, init) => {
      if (mode === 'hang') {
        return new Promise((_resolve, reject) => {
          if (init.signal?.aborted) {
            reject(Object.assign(new Error('aborted'), { name: 'AbortError', aborted: true }));
            return;
          }
          init.signal?.addEventListener('abort', () => {
            reject(Object.assign(new Error('aborted'), { name: 'AbortError', aborted: true }));
          }, { once: true });
        });
      }
      return {
        ok: true,
        status: 200,
        headers: new Headers({ 'X-CTAmap-Precision': 'native' }),
        async json() {
          return {
            precision: 'native',
            files: [{ year: 1999, bytes: 10, url: '/api/download?year=1999', formats: { shp: { size: 1 } } }],
            scope: { availableYears: [1999] },
          };
        },
      };
    },
  });
  await dl.api.loadFiles(30);
  assert.equal(dl.state.loading.value, false);
  assert.match(dl.state.error.value, /下载年份暂不可用/);
  assert.doesNotMatch(dl.state.error.value, /HTTP|下载清单读取超时|\/api\/|接口/);
  assert.equal(dl.state.selectedYear.value, null);
  mode = 'ok';
  await dl.api.loadFiles();
  assert.equal(dl.state.error.value, '');
  assert.equal(dl.state.loading.value, false);
  assert.equal(dl.state.years.value.join(','), '1999');
});

test('Downloads HEAD size request times out to error state and retry resolves size', async () => {
  let headMode = 'hang';
  let headAborted = false;
  const dl = createDownloads({
    fetchHook: async (_url, init) => {
      if (init.method === 'HEAD') {
        if (headMode === 'hang') {
          return new Promise((_resolve, reject) => {
            init.signal?.addEventListener('abort', () => {
              headAborted = true;
              reject(Object.assign(new Error('aborted'), { name: 'AbortError', aborted: true }));
            }, { once: true });
          });
        }
        return {
          ok: true,
          status: 200,
          headers: new Headers({
            'X-CTAmap-Year': '1999',
            'Content-Length': '2048',
          }),
        };
      }
      throw new Error(`unexpected ${init.method || 'GET'} ${_url}`);
    },
  });
  const row = dl.api.normalizeFile({
    year: 1999,
    bytes: 10,
    version: 'v1',
    url: '/api/download?year=1999',
    formats: { shp: { size: null }, kml: { size: null }, geojson: { size: null } },
  }, 'native');
  dl.state.files.value = [row];
  dl.state.selectedYear.value = 1999;
  dl.state.selectedFormat.value = 'shp';
  dl.state.selectedLayer.value = null;

  await dl.api.calculateSelectedSize(30);
  assert.equal(headAborted, true);
  assert.equal(row.sizeStates.shp, 'error');
  assert.equal(dl.api.sizeText(row, 'shp'), '计算失败，可重试');

  headMode = 'ok';
  await dl.api.calculateSelectedSize();
  assert.equal(row.sizeStates.shp, undefined);
  assert.equal(row.formats.shp.size, 2048);
  assert.equal(dl.api.sizeText(row, 'shp'), '2.00 KB');
});

test('Downloads loadFullList timeout preserves fullList error and retry succeeds', async () => {
  let mode = 'hang';
  const dl = createDownloads({
    fetchHook: async (_url, init) => {
      if (mode === 'hang') {
        return new Promise((_resolve, reject) => {
          if (init.signal?.aborted) {
            reject(Object.assign(new Error('aborted'), { name: 'AbortError', aborted: true }));
            return;
          }
          init.signal?.addEventListener('abort', () => {
            reject(Object.assign(new Error('aborted'), { name: 'AbortError', aborted: true }));
          }, { once: true });
        });
      }
      return {
        ok: true,
        status: 200,
        headers: new Headers({ 'X-CTAmap-Precision': 'native' }),
        async json() {
          return {
            precision: 'native',
            files: [{ year: 1999, bytes: 10, url: '/api/download?year=1999', formats: { shp: { size: 1 } } }],
            scope: { availableYears: [1999] },
          };
        },
      };
    },
  });
  await dl.api.loadFullList(30);
  assert.equal(dl.state.fullListState.value, 'error');
  assert.match(dl.state.fullListError.value, /全部年度清单读取失败/);
  assert.doesNotMatch(dl.state.fullListError.value, /HTTP|下载清单读取超时|\/api\/|接口/);
  mode = 'ok';
  await dl.api.loadFullList();
  assert.equal(dl.state.fullListState.value, 'ready');
  assert.equal(dl.state.fullListError.value, '');
  assert.equal(dl.state.years.value.join(','), '1999');
});
