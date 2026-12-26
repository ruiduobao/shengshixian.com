/*
 * Dedicated lightweight regression for composed-home-20261222.
 * Static contract + in-memory vm checks for Home timeouts/event/error copy,
 * Downloads error sanitization/copy, and non-component shared styles.
 * No network/browser; run: node --test qa/test_composed_home.mjs
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const HOME_PATH = new URL('../src/views/Home.vue', import.meta.url);
const DOWNLOADS_PATH = new URL('../src/views/Downloads.vue', import.meta.url);
const STYLE_PATH = new URL('../src/style.css', import.meta.url);

function createHangingFetch(onAbort) {
  return (_url, init = {}) => new Promise((_resolve, reject) => {
    const fail = () => {
      if (typeof onAbort === 'function') onAbort();
      reject(Object.assign(new Error('aborted'), { name: 'AbortError', aborted: true }));
    };
    if (init.signal?.aborted) return fail();
    init.signal?.addEventListener('abort', fail, { once: true });
  });
}

function createHome({ fetchHook = null } = {}) {
  const source = fs.readFileSync(HOME_PATH, 'utf8');
  const scriptMatch = source.match(/<script setup>([\s\S]*?)<\/script>/);
  assert.ok(scriptMatch, 'Home.vue missing script setup');
  const script = scriptMatch[1].replace(/^import[\s\S]*?from\s+['"][^'"]+['"];?[ \t]*$/gm, '');
  const ref = (value) => ({ value });
  const computed = (fn) => ({ get value() { return fn(); } });
  const lifecycle = { mounted: [], unmounted: [] };
  const events = [];
  const windowMock = {
    dispatchEvent(event) { events.push(event.type); return true; },
    confirm() { return true; },
    location: { search: '', href: 'http://localhost/' },
  };
  class CustomEventMock { constructor(type) { this.type = type; } }
  const root = 'a'.repeat(64);
  const host = {
    ref, computed,
    maritimePaths: () => [], maritimeSegments: [],
    resolveUnitSummaryView: () => ({ state: 'ready', summary: { kind: 'whole', levels: [], specialCount: 0 } }),
    fetchNativeLevelCounts: async (value) => ({
      ok: true, year: Number(value), rootVersion: root,
      province: 1, prefecture: 0, county: 0, total: 1,
    }),
    watch: () => {},
    onMounted: (fn) => lifecycle.mounted.push(fn),
    onBeforeUnmount: (fn) => lifecycle.unmounted.push(fn),
    AbortController, setTimeout, clearTimeout, console, URL, URLSearchParams,
    window: windowMock, CustomEvent: CustomEventMock,
    fetch: async (url, init = {}) => {
      if (typeof fetchHook === 'function') return await fetchHook(url, init);
      const u = new URL(url, 'http://localhost');
      if (u.pathname === '/api/files') {
        return {
          ok: true, status: 200,
          headers: { get: (name) => (String(name).toLowerCase() === 'x-ctamap-precision' ? 'native' : '') },
          async json() { return { precision: 'native', files: [], scope: { availableYears: [] } }; },
        };
      }
      if (u.pathname === '/api/features') {
        return {
          ok: true, status: 200,
          headers: { get: (name) => (String(name).toLowerCase() === 'x-ctamap-root-version' ? root : '') },
          async json() {
            return {
              type: 'FeatureCollection', rootVersion: root,
              features: [{
                geometry: { type: 'Polygon', coordinates: [[[116, 39], [117, 39], [117, 40], [116, 39]]] },
                properties: { featureId: 'f-1', code: '110000', name: '合成省', level: 'province', provinceCode: '110000', year: 2026, kind: '省' },
              }],
            };
          },
        };
      }
      throw new Error(`unexpected fetch ${u.pathname}`);
    },
  };
  host.__lifecycle = lifecycle;
  const context = vm.createContext(host);
  const expose = `\n;globalThis.__home = {
    loadYear, loadDownloadContract, selectDownloadYear,
    features, events: () => [],
    state: { year, error, loading, features, downloadState, downloadError, downloadYears,
      downloadStatusText, downloadState_ready: downloadState }
  };`;
  vm.runInContext(script + expose, context, { filename: 'Home.vue#script-setup' });
  return { api: context.__home, state: context.__home.state, events, source };
}

function createDownloads() {
  const source = fs.readFileSync(DOWNLOADS_PATH, 'utf8');
  const scriptMatch = source.match(/<script setup>([\s\S]*?)<\/script>/);
  assert.ok(scriptMatch, 'Downloads.vue missing script setup');
  const script = scriptMatch[1].replace(/^import[\s\S]*?from\s+['"][^'"]+['"];?[ \t]*$/gm, '');
  const ref = (value) => ({ value });
  const computed = (fn) => ({ get value() { return fn(); } });
  const lifecycle = { mounted: [], unmounted: [] };
  const sanitizeCalls = [];
  const windowMock = {
    location: { pathname: '/download', search: '', href: 'http://localhost/download' },
    history: { replaceState(_state, _title, url) { windowMock.location.href = String(url); } },
    addEventListener() {}, removeEventListener() {},
  };
  const host = {
    ref, computed,
    watch: () => {},
    onMounted: (fn) => lifecycle.mounted.push(fn),
    onUnmounted: (fn) => lifecycle.unmounted.push(fn),
    defineAsyncComponent: () => ({ name: 'UnitCountSummary' }),
    AbortController, setTimeout, clearTimeout, console, URL, URLSearchParams,
    window: windowMock,
    sanitizePublicMessage(text, fallback = '') {
      sanitizeCalls.push(String(text));
      if (typeof text !== 'string') return fallback;
      const cleaned = text.replace(/\b[0-9a-fA-F]{32,128}\b/g, '[已隐藏]').replace(/\s+/g, ' ').trim();
      return cleaned || fallback;
    },
    fetch: async () => { throw new Error('unexpected fetch'); },
  };
  host.__lifecycle = lifecycle;
  const context = vm.createContext(host);
  const expose = `\n;globalThis.__downloads = {
    responseStatusError, fetchFilesList,
    state: { selectedFormat, selectedLayer, selectedYear },
  };`;
  vm.runInContext(script + expose, context, { filename: 'Downloads.vue#script-setup' });
  return { api: context.__downloads, state: context.__downloads.state, source, sanitizeCalls };
}

test('Home keeps clickable years and adds timeout guards plus friendly map error copy', () => {
  const source = fs.readFileSync(HOME_PATH, 'utf8');
  const template = source.match(/<template>([\s\S]*?)<\/template>/)?.[1] || '';
  assert.match(source, /const FEATURES_TIMEOUT_MS = 20000/);
  assert.match(source, /const DOWNLOAD_TIMEOUT_MS = 15000/);
  assert.match(source, /async function loadYear\(value, timeoutMs = FEATURES_TIMEOUT_MS\)/);
  assert.match(source, /async function loadDownloadContract\(timeoutMs = DOWNLOAD_TIMEOUT_MS\)/);
  assert.match(source, /timedOut = true[\s\S]*?controller\.abort\(\)/);
  assert.match(source, /clearTimeout\(timer\)/);
  assert.match(source, /error\.value = '地图暂时无法加载，请稍后重试。'/);
  assert.doesNotMatch(source, /地图数据加载失败，请检查数据服务后重试。\$\{e\.message\}/);
  assert.match(source, /window\.dispatchEvent\(new CustomEvent\('ctamap:first-geometry'\)\)/);
  assert.match(template, /v-if="downloadYears\.length" class="download-years"/);
  assert.match(template, /@click="selectDownloadYear\(availableYear\)"/);
  assert.match(template, /downloadState === 'error'[^>]*@click="loadDownloadContract\(\)"/);
  assert.match(source, /\.download-controls \.download-retry\{/);
  const style = source.match(/<style scoped>([\s\S]*?)<\/style>/)?.[1] || '';
  assert.match(style, /@media\(max-width:1040px\)/);
  assert.match(style, /@media\(max-width:800px\)/);
  assert.match(style, /@media\(max-width:380px\)/);
  assert.doesNotMatch(source, /基底原始精度统计|地图实绘|00 载体|仅名录|stats-policy|不使用旧目录计数/);
});

test('Home timeout aborts feature and download requests with friendly state and retry preserved', async () => {
  let featureAborted = false;
  const home = createHome({
    fetchHook: (url, init) => {
      if (String(url).startsWith('/api/features')) {
        return createHangingFetch(() => { featureAborted = true; })(url, init);
      }
      throw new Error(`unexpected ${url}`);
    },
  });
  await home.api.loadYear(2026, 25);
  assert.equal(featureAborted, true);
  assert.equal(home.state.loading.value, false);
  assert.equal(home.state.error.value, '地图暂时无法加载，请稍后重试。');
  assert.equal(home.state.features.value.length, 0);

  let downloadAborted = false;
  const downloads = createHome({
    fetchHook: (url, init) => {
      if (String(url).startsWith('/api/files')) return createHangingFetch(() => { downloadAborted = true; })(url, init);
      throw new Error(`unexpected ${url}`);
    },
  });
  await downloads.api.loadDownloadContract(25);
  assert.equal(downloadAborted, true);
  assert.equal(downloads.state.downloadState.value, 'error');
  assert.equal(downloads.state.downloadError.value, '下载信息读取超时，请稍后重试');
});

test('Home success dispatches first-geometry once and preserves the real download-year selection', async () => {
  const home = createHome();
  await home.api.loadYear(2026);
  assert.equal(home.state.features.value.length, 1);
  await home.api.loadYear(2026);
  assert.deepEqual(home.events, ['ctamap:first-geometry']);
  const source = home.source;
  assert.match(source, /firstGeometryNotified = true/);
  assert.match(source, /if \(features\.value\.length && !firstGeometryNotified\)/);
});

test('Downloads combines legacy-copy UI labels with legacy-errors sanitizePublicMessage', async () => {
  const downloads = createDownloads();
  const { source, api, sanitizeCalls } = downloads;
  assert.match(source, /import \{ sanitizePublicMessage \} from '\.\.\/publicErrors\.js'/);
  assert.doesNotMatch(source, /溯源标识：|版本标注：|file\.sourceVersion|共享现代参考/);
  assert.match(source, /现代共享参考/);
  assert.match(source, /const UnitCountSummary = typeof defineAsyncComponent === 'function'/);
  assert.match(source, /下载服务暂不可用，请稍后重试。/);
  assert.match(source, /复制失败，请手动复制。/);

  const err503 = await api.responseStatusError({
    status: 503,
    async json() { return { error: 'NATIVE_FEATURES_PHASE_ROOT_SHA256 ' + 'a'.repeat(64) }; },
  });
  assert.equal(err503.message, '下载服务暂不可用，请稍后重试。');
  assert.equal(sanitizeCalls.length, 1);
  assert.equal(err503.message.includes('NATIVE_FEATURES'), false);
  assert.equal(err503.message.includes('HTTP'), false);

  const err500internal = await api.responseStatusError({
    status: 500,
    async json() { return { error: '/api/files?year=2026 scope.availableYears' }; },
  });
  assert.equal(err500internal.message, '下载信息暂时不可用，请稍后重试。');

  const err500safe = await api.responseStatusError({
    status: 500,
    async json() { return { error: '服务维护中' + ' ' + 'b'.repeat(64) }; },
  });
  assert.equal(err500safe.message, '服务维护中 [已隐藏]');

  const err503plain = await api.responseStatusError({
    status: 503,
    async json() { return { error: '下载服务暂不可用' }; },
  });
  assert.equal(err503plain.message, '下载服务暂不可用，请稍后重试。');
});

test('style.css unions prior view-error controls and legacy-a11y skip-link/focus without guide-tip changes', () => {
  const css = fs.readFileSync(STYLE_PATH, 'utf8');
  for (const selector of ['.skip-link', '.skip-link:focus-visible', '.site-main:focus',
    '.view-error__hint', '.view-error__actions', '.view-error__action', '.view-error__detail']) {
    assert.ok(css.includes(selector), `missing ${selector}`);
  }
  assert.match(css, /\/\* ---------- 跳转链接 \/ 主体 \/ 页脚 ---------- \*\//);
});
