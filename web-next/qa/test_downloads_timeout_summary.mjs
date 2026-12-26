/*
 * Downloads timeout-abort / retry / async-summary regression (synthetic fixtures only).
 * Covers timeout abort signals, explicit abort distinction, 503/non-native/empty
 * semantics, retry recovery for catalog/full-list/HEAD, late response isolation,
 * and lazy-loaded UnitCountSummary.
 * Run: node --test qa/test_downloads_timeout_summary.mjs
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const DOWNLOADS_PATH = new URL('../src/views/Downloads.vue', import.meta.url);
const REAL_FILES_RESPONSE = JSON.parse(fs.readFileSync(new URL('./fixtures/real-files-response.json', import.meta.url), 'utf8'));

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

function abortError() {
  return Object.assign(new Error('aborted'), { name: 'AbortError', aborted: true });
}

function hangingFetch(onAbort) {
  return (_url, init = {}) => new Promise((_resolve, reject) => {
    if (init.signal?.aborted) {
      if (typeof onAbort === 'function') onAbort();
      reject(abortError());
      return;
    }
    init.signal?.addEventListener('abort', () => {
      if (typeof onAbort === 'function') onAbort();
      reject(abortError());
    }, { once: true });
  });
}

function nativeResponse({ files = [], scope = { availableYears: [1999] }, precision = 'native' } = {}) {
  return {
    ok: true,
    status: 200,
    headers: new Headers({ 'X-CTAmap-Precision': precision }),
    async json() {
      return {
        precision,
        files,
        scope,
      };
    },
  };
}

function createDownloads({ fetchHook = null, defineAsyncComponent = undefined, search = '' } = {}) {
  const source = fs.readFileSync(DOWNLOADS_PATH, 'utf8');
  const scriptMatch = source.match(/<script setup>([\s\S]*?)<\/script>/);
  if (!scriptMatch) throw new Error('Downloads.vue missing script setup');
  const script = scriptMatch[1].replace(/^import[\s\S]*?from\s+['"][^'"]+['"];?[ \t]*$/gm, '');
  const ref = (value) => ({ value });
  const computed = (fn) => ({ get value() { return fn(); } });
  const lifecycle = { mounted: [], unmounted: [] };
  const loc = { pathname: '/download', search, href: `http://localhost/download${search}` };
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
  if (typeof defineAsyncComponent === 'function') host.defineAsyncComponent = defineAsyncComponent;
  host.__lifecycle = lifecycle;
  const context = vm.createContext(host);
  const expose = `\n;globalThis.__downloads = {
    loadFiles, loadFullList, loadYearMeta, selectYear, calculateSelectedSize, fetchFilesList, normalizeFile, sizeText,
    downloadUrl, fileName, cardLinkFile, syncSelectedFormat, fileSize, UnitCountSummary, isPreviewWholeRow, isVerifiedWholeFourLayerRow,
    unmount: () => { for (const fn of __lifecycle.unmounted) fn() },
    state: { years, files, loading, error, selectedYear, selectedFormat, selectedLayer,
      selectionState, selectionError, fullListState, fullListError, manifestPrecision, sortedFiles,
      selectedFile, activeFile, showWholeFourLayerNote, yearOptions, formatLabel, segments, selectedAvailableFormats,
      selectedWholeFile, linkAllowed, batchFiles, visibleYears, nonNativeLinkNotice, layerNotice, layerTrusted,
      totalBytes, availableYearCount }
  };`;
  vm.runInContext(script + expose, context, { filename: 'Downloads.vue#script-setup' });
  return { api: context.__downloads, state: context.__downloads.state, source };
}

test('Downloads summary component is lazy-loaded and vm fallback remains safe', () => {
  const source = fs.readFileSync(DOWNLOADS_PATH, 'utf8');
  assert.doesNotMatch(source, /import\s+UnitCountSummary\s+from/);
  assert.doesNotMatch(source, /from\s+['"]\.\.\/components\/UnitCountSummary\.vue['"]/);
  assert.match(
    source,
    /typeof defineAsyncComponent === 'function'[\s\S]*?defineAsyncComponent\(\(\) => import\('\.\.\/components\/UnitCountSummary\.vue'\)\)/,
  );
  assert.match(source, /<UnitCountSummary[\s\S]*?:year="selectedYear"/);
  assert.match(source, /@click="loadFiles\(\)"/);
  assert.match(source, /@click="loadFullList\(\)"/);
  assert.match(source, /@retry-size="calculateSelectedSize\(\)"/);
  assert.match(source, /@refresh-files="loadFullList\(\)"/);

  const fallback = createDownloads();
  assert.equal(fallback.api.UnitCountSummary.name, 'UnitCountSummary');
  let loaderSeen = null;
  const lazy = createDownloads({
    defineAsyncComponent: (loader) => {
      loaderSeen = loader;
      return { lazy: true };
    },
  });
  assert.deepEqual(lazy.api.UnitCountSummary, { lazy: true });
  assert.equal(typeof loaderSeen, 'function');
});

test('Downloads fetchFilesList timeout aborts signal; 503, non-native and explicit abort stay distinct', async () => {
  let aborted = false;
  const timedOut = createDownloads({
    fetchHook: (_url, init) => hangingFetch(() => { aborted = true; })(_url, init),
  });
  await assert.rejects(
    () => timedOut.api.fetchFilesList(null, { timeoutMs: 30 }),
    (err) => err && err.code === 'timeout' && /下载清单读取超时/.test(err.message),
  );
  assert.equal(aborted, true, 'timeout must abort the fetch signal');

  const failed503 = createDownloads({
    fetchHook: async () => ({
      ok: false,
      status: 503,
      headers: new Headers(),
      async json() { return { error: '下载服务暂不可用' }; },
    }),
  });
  await assert.rejects(
    () => failed503.api.fetchFilesList(null),
    (err) => err && !err.code && err.message === '下载服务暂不可用，请稍后重试。' && !/HTTP|503|\/api\//.test(err.message),
  );

  const nonNative = createDownloads({
    fetchHook: async () => ({
      ok: true,
      status: 200,
      headers: new Headers(),
      async json() { return { files: [{ year: 1999, formats: {} }] }; },
    }),
  });
  const listing = await nonNative.api.fetchFilesList(null);
  assert.equal(listing.listingPrecision, '');
  assert.equal(listing.entries.length, 0);
  assert.equal(listing.scopeYears, undefined);

  const explicitAbort = createDownloads({
    fetchHook: async () => { throw abortError(); },
  });
  await assert.rejects(
    () => explicitAbort.api.fetchFilesList(null, { timeoutMs: 1000 }),
    (err) => err && err.name === 'AbortError' && err.code === undefined && !/超时/.test(err.message),
  );
});

test('Downloads loadFiles timeout becomes retryable error, not fake empty', async () => {
  let mode = 'hang';
  const dl = createDownloads({
    fetchHook: async (_url, init) => {
      if (mode === 'hang') return await hangingFetch()(_url, init);
      return nativeResponse({
        files: [{ year: 1999, bytes: 10, url: '/api/download?year=1999', formats: { shp: { size: 1 } } }],
        scope: { availableYears: [1999] },
      });
    },
  });
  await dl.api.loadFiles(30);
  assert.equal(dl.state.loading.value, false);
  assert.equal(dl.state.error.value, '下载年份暂不可用，请稍后重试。');
  assert.equal(dl.state.years.value.length, 0);
  assert.equal(dl.state.selectedYear.value, null);
  assert.notEqual(dl.state.selectionState.value, 'empty', 'timeout must not be reported as empty listing');

  mode = 'ok';
  await dl.api.loadFiles();
  assert.equal(dl.state.error.value, '');
  assert.equal(dl.state.loading.value, false);
  assert.equal(dl.state.years.value.join(','), '1999');
  assert.equal(dl.state.selectedYear.value, 1999);
  assert.equal(dl.state.selectionState.value, 'ready');
});

test('Downloads real empty listing stays empty rather than timeout or error', async () => {
  const empty = createDownloads({
    fetchHook: async () => nativeResponse({ files: [], scope: { availableYears: [] } }),
  });
  await empty.api.loadFiles(200);
  assert.equal(empty.state.loading.value, false);
  assert.equal(empty.state.error.value, '');
  assert.equal(empty.state.years.value.length, 0);
  assert.equal(empty.state.selectedYear.value, null);
  assert.equal(empty.state.selectionState.value, 'empty');

  const failed = createDownloads({
    fetchHook: async () => ({ ok: false, status: 503, headers: new Headers(), async json() { return { error: '下载服务暂不可用' }; } }),
  });
  await failed.api.loadFiles(200);
  assert.equal(failed.state.error.value, '下载年份暂不可用，请稍后重试。');
  assert.equal(failed.state.selectionState.value, 'idle');
});

test('Downloads loadFiles late older response cannot overwrite newer result', async () => {
  let releaseFirst;
  let call = 0;
  const dl = createDownloads({
    fetchHook: async () => {
      call += 1;
      if (call === 1) return await new Promise((resolve) => { releaseFirst = resolve; });
      return nativeResponse({
        files: [{ year: 1999, bytes: 10, url: '/api/download?year=1999', formats: { shp: { size: 1 } } }],
        scope: { availableYears: [1999] },
      });
    },
  });
  const first = dl.api.loadFiles(2000);
  await waitFor(() => typeof releaseFirst === 'function', 'old catalog request pending');
  await dl.api.loadFiles(2000);
  assert.equal(dl.state.years.value.join(','), '1999');
  assert.equal(dl.state.selectedYear.value, 1999);
  releaseFirst(nativeResponse({
    files: [{ year: 1960, bytes: 10, url: '/api/download?year=1960', formats: { shp: { size: 1 } } }],
    scope: { availableYears: [1960] },
  }));
  await first;
  await new Promise((resolve) => setTimeout(resolve, 5));
  assert.equal(dl.state.error.value, '');
  assert.equal(dl.state.loading.value, false);
  assert.equal(dl.state.years.value.join(','), '1999');
  assert.equal(dl.state.selectedYear.value, 1999);
  assert.equal(dl.state.files.value.some((file) => file.year === 1960), false);
});

test('Downloads loadFullList timeout is retryable and does not alter selected year', async () => {
  let mode = 'hang';
  const dl = createDownloads({
    fetchHook: async (_url, init) => {
      if (mode === 'hang') return await hangingFetch()(_url, init);
      return nativeResponse({
        files: [{ year: 1999, bytes: 10, url: '/api/download?year=1999', formats: { shp: { size: 1 } } }],
        scope: { availableYears: [1999] },
      });
    },
  });
  await dl.api.loadFullList(30);
  assert.equal(dl.state.fullListState.value, 'error');
  assert.equal(dl.state.fullListError.value, '全部年度清单读取失败，请稍后重试。');
  assert.equal(dl.state.selectedYear.value, null);

  mode = 'ok';
  await dl.api.loadFullList();
  assert.equal(dl.state.fullListState.value, 'ready');
  assert.equal(dl.state.fullListError.value, '');
  assert.equal(dl.state.years.value.join(','), '1999');
});

test('Downloads HEAD size timeout surfaces error state and retry resolves size', async () => {
  let headMode = 'hang';
  let headAborted = false;
  const dl = createDownloads({
    fetchHook: async (_url, init) => {
      if (init.method === 'HEAD') {
        if (headMode === 'hang') return await hangingFetch(() => { headAborted = true; })(_url, init);
        return {
          ok: true,
          status: 200,
          headers: new Headers({ 'X-CTAmap-Year': '1999', 'Content-Length': '2048' }),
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


function fullWholeRow({ year = 1999, formats = ['gpkg'], bytes = 112000000 } = {}) {
  const formatMap = {};
  for (const fmt of formats) {
    formatMap[fmt] = fmt === 'gpkg'
      ? { size: bytes, sha256: 'b'.repeat(64), url: `/api/download?year=${year}&format=gpkg` }
      : { size: 75000000, sha256: (fmt === 'shp' ? 'c' : fmt === 'kml' ? 'd' : 'e').repeat(64), url: `/api/download?year=${year}&format=${fmt}` };
  }
  return {
    year,
    bytes,
    version: 'layer-native-v1',
    source: 'R1',
    precision: 'native',
    url: `/api/download?year=${year}`,
    formats: {},
    layers: { province: { bytes: 1, precision: 'native', sourceSha256: 'a'.repeat(64), materialVersion: 'm' } },
    whole: {
      version: 'layer-native-v1',
      precision: 'native',
      source: 'R1',
      layers: ['province', 'prefecture', 'county', 'maritime'],
      indexSha256: 'a'.repeat(64),
      formats: formatMap,
      url: `/api/download?year=${year}`,
    },
  };
}

function layerRowFor(year, code, formats = ['gpkg', 'shp', 'kml', 'geojson']) {
  const formatMap = {};
  for (const fmt of formats) {
    if (fmt === 'gpkg') continue;
    formatMap[fmt] = { size: 100 + fmt.length, sha256: 'f'.repeat(64), url: `/api/download?year=${year}&format=${fmt}&layer=${code}` };
  }
  return {
    year,
    bytes: 200,
    version: 'layer-native-v1',
    precision: 'native',
    source: 'R1',
    sourceVersion: 'R1',
    sourceSha256: 'a'.repeat(64),
    sha256: 'b'.repeat(64),
    materialVersion: 'admin-layer-v1-test',
    shared: false,
    historicalUse: false,
    temporal: 'annual-snapshot',
    formats: formatMap,
  };
}

test('Downloads real gpkg-only whole listing exposes no other format, never HEAD-probes, and clamps direct params', async () => {
  const headCalls = [];
  const gpkgOnlyResponse = () => nativeResponse({
    files: [fullWholeRow({ year: 1999, formats: ['gpkg'] })],
    scope: { availableYears: [1999] },
  });
  const dl = createDownloads({
    fetchHook: async (url, init) => {
      if (init.method === 'HEAD') { headCalls.push(url); throw new Error('unexpected HEAD'); }
      if (String(url).startsWith('/api/files')) return gpkgOnlyResponse();
      throw new Error(`unexpected fetch ${url}`);
    },
  });
  await dl.api.loadFiles();
  assert.equal(dl.state.selectionState.value, 'ready');
  assert.equal(dl.state.selectedYear.value, 1999);
  assert.deepEqual([...dl.state.selectedAvailableFormats.value], ['gpkg']);
  assert.equal(dl.state.selectedFormat.value, 'gpkg');
  assert.equal(dl.api.downloadUrl(dl.state.activeFile.value), '/api/download?year=1999&format=gpkg');
  assert.equal(dl.state.linkAllowed.value, true);
  dl.state.selectedFormat.value = 'shp';
  await dl.api.calculateSelectedSize();
  assert.equal(headCalls.length, 0, 'unavailable whole format must not trigger HEAD or cache side effects');
  assert.equal(dl.state.selectedAvailableFormats.value.includes('shp'), false);
  assert.equal(dl.api.downloadUrl(dl.state.activeFile.value, 'shp'), '/api/download?year=1999&format=shp');
  dl.state.selectedFormat.value = 'gpkg';

  const direct = createDownloads({
    search: '?year=1999&format=shp',
    fetchHook: async (url, init) => {
      if (init.method === 'HEAD') { headCalls.push(url); throw new Error('unexpected HEAD'); }
      if (String(url).startsWith('/api/files')) return gpkgOnlyResponse();
      throw new Error(`unexpected fetch ${url}`);
    },
  });
  await direct.api.loadFiles();
  assert.equal(direct.state.selectedFormat.value, 'gpkg', 'direct unavailable format param must clamp to an actual format');
  assert.equal(direct.api.downloadUrl(direct.state.activeFile.value), '/api/download?year=1999&format=gpkg');
  assert.equal(headCalls.length, 0);
});

test('Downloads mixed real formats keep old full formats and per-layer four formats, filtering list/batch/direct', async () => {
  const responseFiles = [
    fullWholeRow({ year: 1999, formats: ['gpkg'] }),
    fullWholeRow({ year: 1960, formats: ['gpkg', 'shp', 'kml', 'geojson'] }),
    { ...fullWholeRow({ year: 1961, formats: ['gpkg', 'shp'] }), layers: {
      province: layerRowFor(1961, 'province'),
      prefecture: layerRowFor(1961, 'prefecture'),
      county: layerRowFor(1961, 'county'),
      maritime: { ...layerRowFor(1961, 'maritime'), shared: true, historicalUse: false, temporal: 'shared-modern-reference', materialVersion: 'maritime-v1-df79084baadc' },
    } },
  ];
  const dl = createDownloads({
    search: '?year=1960&format=shp',
    fetchHook: async (url, init) => {
      if (init.method === 'HEAD') throw new Error('unexpected HEAD');
      if (String(url).startsWith('/api/files')) return nativeResponse({ files: responseFiles, scope: { availableYears: [1960, 1961, 1999] } });
      throw new Error(`unexpected fetch ${url}`);
    },
  });
  await dl.api.loadFiles();
  assert.equal(dl.state.selectedYear.value, 1960);
  assert.deepEqual([...dl.state.selectedAvailableFormats.value], ['gpkg', 'shp', 'kml', 'geojson']);
  assert.equal(dl.state.selectedFormat.value, 'shp');
  assert.equal(dl.api.downloadUrl(dl.state.activeFile.value), '/api/download?year=1960&format=shp');
  assert.deepEqual(Array.from(dl.state.batchFiles.value).map((row) => row.year), [1960, 1961], 'batch only includes years with the selected format');
  const cards = Array.from(dl.state.sortedFiles.value).map((file) => ({ year: file.year, file }));
  assert.equal(dl.api.cardLinkFile(cards.find((item) => item.year === 1999)), null);
  assert.ok(dl.api.cardLinkFile(cards.find((item) => item.year === 1960)));
  assert.ok(dl.api.cardLinkFile(cards.find((item) => item.year === 1961)));

  dl.api.selectYear(1999);
  assert.equal(dl.state.selectedFormat.value, 'gpkg', 'selecting a gpkg-only year clamps the selected format');
  assert.equal(dl.api.downloadUrl(dl.state.activeFile.value), '/api/download?year=1999&format=gpkg');
  assert.deepEqual(Array.from(dl.state.batchFiles.value).map((row) => row.year), [1960, 1961, 1999]);

  dl.state.selectedLayer.value = 'province';
  dl.api.syncSelectedFormat();
  assert.equal(dl.state.selectedYear.value, 1999);
  assert.equal(dl.state.selectionState.value, 'ready');
  // Layer data exists only for 1961 in this synthetic listing; select it.
  dl.api.selectYear(1961);
  dl.state.selectedLayer.value = 'province';
  dl.api.syncSelectedFormat();
  assert.equal(dl.state.layerTrusted.value, true);
  assert.deepEqual([...dl.state.selectedAvailableFormats.value], ['gpkg', 'shp', 'kml', 'geojson']);
  dl.state.selectedFormat.value = 'shp';
  assert.equal(dl.api.downloadUrl(dl.state.activeFile.value), '/api/download?year=1961&format=shp&layer=province');
  assert.equal(dl.state.linkAllowed.value, true);
});

test('Downloads visible copy drops internal API/whole/layer jargon and duplicate warnings', () => {
  const source = fs.readFileSync(DOWNLOADS_PATH, 'utf8');
  const template = source.slice(source.indexOf('<template>'), source.lastIndexOf('</template>'));
  assert.doesNotMatch(template, /\/api\/files|scope\.availableYears|实际文件年份|真实四层整包|沿用旧无 layer URL|本地研究批次/);
  assert.doesNotMatch(template, /不加总|不代表公开发布|原 81 条/);
  assert.match(template, /(?:可下载|选择).*年份/);
  assert.match(template, /图层/);
  const batch = fs.readFileSync(new URL('../src/components/BatchDownload.vue', import.meta.url), 'utf8');
  assert.doesNotMatch(batch, /真实四层整包|R1\/R2 仅作溯源标识|非可信原精度，不提供链接/);
  const format = fs.readFileSync(new URL('../src/components/AnnualFormat.vue', import.meta.url), 'utf8');
  assert.match(format, /available/);
});


test('Downloads real captured /api/files response: five years with all formats, layers retained, incomplete-format variant handled', async () => {
  function rawListing(payload) {
    return { ok: true, status: 200, headers: new Headers({ 'X-CTAmap-Precision': 'native' }), async json() { return payload; } };
  }
  const full = createDownloads({
    fetchHook: async (url, init) => {
      if (init.method === 'HEAD') throw new Error('unexpected HEAD');
      if (String(url) === '/api/files') return rawListing(REAL_FILES_RESPONSE);
      throw new Error('unexpected fetch');
    },
  });
  await full.api.loadFiles();
  assert.equal(full.state.years.value.join(','), '1957,1958,1960,1961,1999');
  assert.equal(full.state.selectedYear.value, 1999);
  assert.deepEqual([...full.state.selectedAvailableFormats.value], ['gpkg', 'shp', 'kml', 'geojson']);
  assert.equal(full.state.selectedFormat.value, 'gpkg');
  assert.equal(full.api.downloadUrl(full.state.activeFile.value), '/api/download?year=1999&format=gpkg');
  full.state.selectedFormat.value = 'shp';
  full.api.syncSelectedFormat();
  assert.equal(full.state.selectedFormat.value, 'shp');
  assert.equal(full.api.downloadUrl(full.state.activeFile.value), '/api/download?year=1999&format=shp');
  assert.deepEqual([...full.state.batchFiles.value].map((row) => row.year), [1957, 1958, 1960, 1961, 1999]);
  const cards = Array.from(full.state.sortedFiles.value).map((file) => ({ year: file.year, file }));
  assert.ok(full.api.cardLinkFile(cards.find((item) => item.year === 1999)));

  // Per-layer four formats are preserved from the same real response.
  full.state.selectedLayer.value = 'province';
  full.api.syncSelectedFormat();
  assert.deepEqual([...full.state.selectedAvailableFormats.value], ['gpkg', 'shp', 'kml', 'geojson']);
  assert.equal(full.api.downloadUrl(full.state.activeFile.value), '/api/download?year=1999&format=shp&layer=province');
  assert.equal(full.state.batchFiles.value.length, 5);
  full.state.selectedLayer.value = null;
  full.api.syncSelectedFormat();

  // Incomplete-format variant: only gpkg in whole formats and no top-level formats.
  const gpkgOnly = {
    precision: 'native',
    files: REAL_FILES_RESPONSE.files.map((row) => ({
      ...row,
      formats: {},
      whole: { ...(row.whole || {}), formats: { gpkg: row.whole.formats.gpkg } },
    })),
  };
  const partial = createDownloads({
    fetchHook: async (url, init) => {
      if (init.method === 'HEAD') throw new Error('unexpected HEAD');
      if (String(url) === '/api/files') return rawListing(gpkgOnly);
      throw new Error('unexpected fetch');
    },
  });
  await partial.api.loadFiles();
  assert.equal(partial.state.selectedYear.value, 1999);
  assert.deepEqual([...partial.state.selectedAvailableFormats.value], ['gpkg']);
  assert.equal(partial.api.downloadUrl(partial.state.activeFile.value), '/api/download?year=1999&format=gpkg');
  assert.equal(partial.state.batchFiles.value.length, 5);
  partial.state.selectedFormat.value = 'shp';
  await partial.api.calculateSelectedSize();
  assert.equal(partial.state.selectedAvailableFormats.value.includes('shp'), false);
});


test('Downloads totals and batch totals follow actual layer/format rows; AnnualFormat copy follows layer scope', async () => {
  function rawListing(payload) {
    return { ok: true, status: 200, headers: new Headers({ 'X-CTAmap-Precision': 'native' }), async json() { return payload; } };
  }
  for (const layer of ['whole', 'province', 'prefecture', 'county', 'maritime']) {
    for (const fmt of ['gpkg', 'shp', 'kml', 'geojson']) {
      const expected = REAL_FILES_RESPONSE.files.reduce((sum, row) => {
        const container = layer === 'whole' ? row.whole : row.layers[layer];
        return sum + container.formats[fmt].size;
      }, 0);
      const search = `?year=1999&format=${fmt}` + (layer === 'whole' ? '' : `&layer=${layer}`);
      const dl = createDownloads({
        search,
        fetchHook: async (url, init) => {
          if (init.method === 'HEAD') throw new Error('unexpected HEAD');
          if (String(url) === '/api/files') return rawListing(structuredClone(REAL_FILES_RESPONSE));
          throw new Error('unexpected fetch');
        },
      });
      await dl.api.loadFiles();
      assert.equal(dl.state.selectedYear.value, 1999);
      assert.equal(dl.state.selectedFormat.value, fmt, `${layer}/${fmt} format`);
      assert.equal(dl.state.totalBytes.value, expected, `${layer}/${fmt} total`);
      assert.equal(dl.state.availableYearCount.value, 5, `${layer}/${fmt} available years`);
      const batchSum = dl.state.batchFiles.value.reduce((sum, row) => sum + (
        fmt === 'gpkg' ? row.bytes : row.formats[fmt].size
      ), 0);
      assert.equal(dl.state.batchFiles.value.length, 5, `${layer}/${fmt} batch rows`);
      assert.equal(batchSum, expected, `${layer}/${fmt} batch selected total`);
    }
  }

  // AnnualFormat copy behavior (VM execute component script with mocked macros).
  const afSource = fs.readFileSync(new URL('../src/components/AnnualFormat.vue', import.meta.url), 'utf8');
  const script = afSource.match(/<script setup>([\s\S]*?)<\/script>/)[1]
    .replace(/^import[\s\S]*?from\s+['"][^'"]+['"];?[ \t]*$/gm, '');
  function scopeText(layer, layers) {
    const props = { modelValue: 'gpkg', available: null, layer, layers };
    const context = vm.createContext({
      computed: (fn) => ({ get value() { return fn(); } }),
      defineProps: () => props,
      defineEmits: () => () => {},
    });
    vm.runInContext(script + '\n;globalThis.__scope = () => scopeText.value;', context);
    return context.__scope();
  }
  assert.equal(scopeText('province', null), '省级数据');
  assert.equal(scopeText('prefecture', null), '地级数据');
  assert.equal(scopeText('county', null), '县级数据');
  assert.equal(scopeText('maritime', null), '十段线数据');
  assert.equal(scopeText(null, ['province', 'prefecture', 'county']), '省、市、县三级数据');
  assert.equal(scopeText(null, ['province', 'prefecture', 'county', 'maritime']), '省、市、县、十段线四层数据');
  assert.match(afSource, /<p>\{\{ scopeText \}\}/);
  assert.doesNotMatch(afSource, /<p>省、市、县三级数据/);
  const downloadsSource = fs.readFileSync(DOWNLOADS_PATH, 'utf8');
  assert.match(downloadsSource, /:layer="layerMode \? activeLayerCode : null"/);
  assert.match(downloadsSource, /:layers="activeFile && Array\.isArray\(activeFile\.layers\)/);
  const homeSource = fs.readFileSync(new URL('../src/views/Home.vue', import.meta.url), 'utf8');
  assert.match(homeSource, /:layers="currentDownloadLayers"/);
});

test('Downloads whole four-layer note is gated by verified whole-row layers, precision and format metadata', async () => {
  const listing = (files) => nativeResponse({ files, scope: { availableYears: files.map((file) => file.year) } })
  const makeDl = (files, search = '') => createDownloads({
    search,
    fetchHook: async (url, init) => {
      if (init.method === 'HEAD') throw new Error('unexpected HEAD')
      if (String(url) === '/api/files' || String(url).startsWith('/api/files?')) return listing(files)
      throw new Error(`unexpected fetch ${url}`)
    },
  })

  const dlFixtureApi = () => makeDl([]).api
  const source = fs.readFileSync(DOWNLOADS_PATH, 'utf8')
  assert.match(source, /<p v-if="showWholeFourLayerNote" class="state" role="note">包含省、地、县与十段线四层数据。<\/p>/)
  assert.doesNotMatch(source, /v-if="activeFile\.whole === true"/)

  // Direct contract guard: whole:true alone, incomplete/precision-less rows, invalid SHA,
  // missing format metadata and preview-only/previewName rows must never promise four layers.
  const validLayers = ['province', 'prefecture', 'county', 'maritime']
  const verifiedWhole = {
    whole: true, precision: 'native', layers: validLayers, indexSha256: 'a'.repeat(64),
    bytes: 10, sha256: 'b'.repeat(64),
    formats: {
      gpkg: { size: 10, sha256: 'b'.repeat(64) },
      shp: { size: 10, sha256: 'c'.repeat(64) },
    },
  }
  assert.equal(dlFixtureApi().isVerifiedWholeFourLayerRow({ ...verifiedWhole, layers: validLayers.slice(0, 3) }), false)
  assert.equal(dlFixtureApi().isVerifiedWholeFourLayerRow({ ...verifiedWhole, precision: '' }), false)
  assert.equal(dlFixtureApi().isVerifiedWholeFourLayerRow({ ...verifiedWhole, layers: ['province', 'prefecture', 'county', 'county'] }), false)
  assert.equal(dlFixtureApi().isVerifiedWholeFourLayerRow({ ...verifiedWhole, indexSha256: '' }), false)
  assert.equal(dlFixtureApi().isVerifiedWholeFourLayerRow({ ...verifiedWhole, indexSha256: 'z'.repeat(64) }), false)
  assert.equal(dlFixtureApi().isVerifiedWholeFourLayerRow(verifiedWhole), true)
  assert.equal(dlFixtureApi().isVerifiedWholeFourLayerRow(verifiedWhole, 'gpkg'), true)
  assert.equal(dlFixtureApi().isVerifiedWholeFourLayerRow({ ...verifiedWhole, sha256: '' }, 'gpkg'), false)
  assert.equal(dlFixtureApi().isVerifiedWholeFourLayerRow({ ...verifiedWhole, formats: { shp: { size: 10, sha256: 'bad' } } }, 'shp'), false)
  assert.equal(dlFixtureApi().isPreviewWholeRow({ previewOnly: true }), true)
  assert.equal(dlFixtureApi().isPreviewWholeRow({ previewName: '本地复核预览' }), true)
  assert.equal(dlFixtureApi().isPreviewWholeRow({ previewOnly: false, previewName: '  ' }), false)
  assert.equal(dlFixtureApi().isVerifiedWholeFourLayerRow({ ...verifiedWhole, previewOnly: true }), false)
  assert.equal(dlFixtureApi().isVerifiedWholeFourLayerRow({ ...verifiedWhole, previewName: '本地复核预览' }), false)
  assert.equal(dlFixtureApi().isVerifiedWholeFourLayerRow({ ...verifiedWhole, previewOnly: true, previewName: '本地复核预览' }, 'gpkg'), false)

  // 1) Verified downloadable whole row: native, all four declared layers, valid index and format metadata.
  const whole = fullWholeRow({ year: 1999, formats: ['gpkg'] })
  const dl = makeDl([whole])
  await dl.api.loadFiles()
  assert.equal(dl.state.selectionState.value, 'ready')
  assert.equal(dl.state.activeFile.value.whole, true)
  assert.equal(dl.state.linkAllowed.value, true)
  assert.equal(dl.state.showWholeFourLayerNote.value, true)

  // 2) Legacy fallback row (no nested whole contract): link can exist without any four-layer promise.
  const legacy = {
    year: 1999, bytes: 10, version: 'legacy-v1', source: 'legacy', precision: 'native',
    url: '/api/download?year=1999', formats: { shp: { size: 5, registered: true } },
  }
  const legacyDl = makeDl([legacy])
  await legacyDl.api.loadFiles()
  assert.equal(legacyDl.state.selectionState.value, 'ready')
  assert.equal(Boolean(legacyDl.state.activeFile.value.whole), false)
  assert.equal(legacyDl.state.showWholeFourLayerNote.value, false)

  // 3) Non-whole layer mode: activeFile is a layer row, never a whole four-layer claim.
  const layerDl = makeDl([{ ...legacy, layers: { province: layerRowFor(1999, 'province') } }])
  await layerDl.api.loadFiles()
  layerDl.state.selectedLayer.value = 'province'
  layerDl.api.syncSelectedFormat()
  assert.equal(layerDl.state.activeFile.value.layer, 'province')
  assert.equal(layerDl.state.showWholeFourLayerNote.value, false)

  // 4) Preview/previewName whole rows preserve normalized metadata and existing link behavior,
  //    but never display the public four-layer promise note.
  for (const [label, patch] of [
    ['previewOnly', { previewOnly: true, previewName: '本地复核预览' }],
    ['previewName only', { previewName: '本地复核预览' }],
  ]) {
    const row = fullWholeRow({ year: 1999, formats: ['gpkg'] })
    Object.assign(row, patch)
    Object.assign(row.whole, patch)
    const preview = makeDl([row])
    await preview.api.loadFiles()
    assert.equal(preview.state.selectionState.value, 'ready', `${label}: listing remains ready`)
    assert.equal(preview.state.activeFile.value.whole, true, `${label}: normalized whole preserved`)
    assert.equal(preview.state.activeFile.value.previewOnly, patch.previewOnly === true, `${label}: previewOnly propagated`)
    assert.equal(preview.state.activeFile.value.previewName, '本地复核预览', `${label}: previewName propagated`)
    assert.equal(preview.state.showWholeFourLayerNote.value, false, `${label}: no public four-layer note`)
    assert.equal(preview.state.linkAllowed.value, true, `${label}: existing preview link behavior unchanged`)
  }

  // 5) Incomplete/malformed whole rows missing a declared layer or verifiable metadata must not show promise or download.
  const incompleteCases = [
    ['missing layer', (row) => { row.whole.layers = ['province', 'prefecture', 'county']; return row }],
    ['missing index sha', (row) => { row.whole.indexSha256 = ''; return row }],
    ['malformed index sha', (row) => { row.whole.indexSha256 = 'z'.repeat(64); return row }],
    ['missing format metadata', (row) => { row.whole.formats = {}; return row }],
    ['malformed format sha', (row) => { row.whole.formats.gpkg.sha256 = 'not-a-sha'; return row }],
  ]
  for (const [label, mutate] of incompleteCases) {
    const row = mutate(fullWholeRow({ year: 1999, formats: ['gpkg'] }))
    const bad = makeDl([row])
    await bad.api.loadFiles()
    assert.equal(bad.state.selectionState.value, 'ready', label)
    assert.notEqual(bad.state.activeFile.value.whole, true, `${label}: must not expose unverified whole row as downloadable`)
    assert.equal(bad.state.showWholeFourLayerNote.value, false, `${label}: must not promise four layers`)
    assert.equal(bad.state.linkAllowed.value, false, `${label}: download link must stay blocked`)
  }
})
