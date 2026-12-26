/*
 * Home available download-year entries regression (synthetic fixtures only).
 * Covers real scope rendering, click selection, unavailable-year rejection,
 * empty/non-native no-dead-link behavior, late response isolation, and the
 * concise public status copy.
 * Run: node --test qa/test_home_download_years.mjs
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import { maritimePaths, maritimeSegments } from '../src/atlas/maritime.js';
import { resolveUnitSummaryView } from '../src/atlas/unitCategorySummary.js';

const HOME_PATH = new URL('../src/views/Home.vue', import.meta.url);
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

function listingResponse(payload, precisionHeader = 'native') {
  return {
    ok: true,
    status: 200,
    headers: {
      get: (name) => (String(name).toLowerCase() === 'x-ctamap-precision' ? precisionHeader : ''),
    },
    async json() { return payload; },
  };
}

function createHome({ fetchHook = null } = {}) {
  const source = fs.readFileSync(HOME_PATH, 'utf8');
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
    fetchNativeLevelCounts: async (value) => ({
      ok: true,
      year: Number(value),
      rootVersion: 'a'.repeat(64),
      province: 1,
      prefecture: 0,
      county: 0,
      total: 1,
    }),
    fetch: async (url, init = {}) => {
      if (typeof fetchHook === 'function') return await fetchHook(url, init);
      const u = new URL(url, 'http://localhost');
      if (u.pathname === '/api/files') {
        return listingResponse({
          precision: 'native',
          files: [{ year: 1999, bytes: 1, url: '/api/download?year=1999', formats: { shp: { size: 1 } } }],
          scope: { availableYears: [1999] },
        });
      }
      if (u.pathname === '/api/features') {
        return { ok: true, async json() { return { type: 'FeatureCollection', features: [] }; } };
      }
      throw new Error(`unexpected fetch ${u.pathname}`);
    },
  };
  host.__lifecycle = lifecycle;
  const context = vm.createContext(host);
  const expose = `\n;globalThis.__home = {
    loadDownloadContract, selectDownloadYear,
    unmount: () => { for (const fn of __lifecycle.unmounted) fn() },
    maritimePathList, maritimeBounds, mapViewBox,
    unitSummaryView, unitSummaryLevels, unitSpecialTotal, downloadAvailableFormats,
    state: { year, format, features, loading, error, stats, statsLoading, statsError,
      downloadState, downloadInfo, downloadError, downloadYears, downloadYearAvailable,
      currentDownloadFile, currentFormatMeta, downloadUrl, downloadStatusText }
  };`;
  vm.runInContext(script + expose, context, { filename: 'Home.vue#script-setup' });
  return { api: context.__home, state: context.__home.state, source };
}

test('Home template exposes real download-year buttons and concise unit copy', () => {
  const source = fs.readFileSync(HOME_PATH, 'utf8');
  const template = source.match(/<template>([\s\S]*?)<\/template>/)?.[1] || '';
  assert.match(template, /v-if="downloadYears\.length" class="download-years"/);
  assert.match(template, /v-for="availableYear in downloadYears"/);
  assert.match(template, /@click="selectDownloadYear\(availableYear\)"/);
  assert.match(template, /aria-label="当前可下载年份"/);
  assert.match(template, /:aria-pressed="Number\(year\) === availableYear \? 'true' : 'false'"/);
  assert.match(template, /class="stats-values"/);
  assert.match(template, /单位统计/);
  assert.doesNotMatch(source, /基底原始精度统计|地图实绘|00 载体|仅名录|stats-policy|不使用旧目录计数/);
  assert.match(source, /function selectDownloadYear\(value\)/);
});

test('Home year buttons render only real /api/files scope years and click selects them', async () => {
  const single = createHome({
    fetchHook: async (url) => {
      const u = new URL(url, 'http://localhost');
      if (u.pathname !== '/api/files') throw new Error('unexpected');
      return listingResponse({
        precision: 'native',
        files: [{ year: 1999, bytes: 112000000, url: '/api/download?year=1999', formats: { shp: { size: 1 } } }],
        scope: { availableYears: [1999] },
      });
    },
  });
  await single.api.loadDownloadContract();
  assert.equal(single.state.year.value, 2026, 'default map year stays unchanged until a click');
  assert.equal(single.state.downloadYears.value.join(','), '1999');
  assert.equal(single.state.downloadYearAvailable.value, false);
  assert.equal(single.state.downloadUrl.value, '');
  assert.match(single.state.downloadStatusText.value, /2026 年数据暂未开放下载/);

  single.api.selectDownloadYear(1999);
  assert.equal(single.state.year.value, 1999);
  assert.equal(single.state.downloadYearAvailable.value, true);
  assert.equal(single.state.downloadUrl.value, '/api/download?year=1999&format=gpkg');
  assert.equal(single.state.downloadStatusText.value, '');

  single.api.selectDownloadYear(2026);
  assert.equal(single.state.year.value, 1999, 'unavailable year must not change selection');
  single.api.selectDownloadYear('1999');
  assert.equal(single.state.year.value, 1999, 'string year click maps to numeric year');
  assert.equal(single.api.unmount(), undefined);
});

test('Home 78-year scope exposes every real year and does not fabricate out-of-range years', async () => {
  const allYears = Array.from({ length: 78 }, (_, index) => 1949 + index);
  const full = createHome({
    fetchHook: async () => listingResponse({
      precision: 'native',
      files: allYears.map((year) => ({
        year,
        bytes: 1000 + (year - 1949),
        url: `/api/download?year=${year}`,
        formats: { shp: { size: 500 }, kml: { size: 500 }, geojson: { size: 500 } },
      })),
      scope: { availableYears: [1900, ...allYears.slice().reverse(), 2099] },
    }),
  });
  await full.api.loadDownloadContract();
  assert.equal(full.state.downloadYears.value.length, 78);
  assert.equal(full.state.downloadYears.value[0], 1949);
  assert.equal(full.state.downloadYears.value.at(-1), 2026);
  assert.equal(full.state.downloadUrl.value, '/api/download?year=2026&format=gpkg');
  full.api.selectDownloadYear(1999);
  assert.equal(full.state.year.value, 1999);
  assert.equal(full.state.downloadUrl.value, '/api/download?year=1999&format=gpkg');
  full.api.selectDownloadYear(1949);
  assert.equal(full.state.year.value, 1949);
  assert.equal(full.state.downloadUrl.value, '/api/download?year=1949&format=gpkg');
  full.api.selectDownloadYear(2099);
  assert.equal(full.state.year.value, 1949);
});

test('Home empty/error listing stays without dead links or year buttons and real years never include fake data', async () => {
  const empty = createHome({
    fetchHook: async () => listingResponse({
      precision: 'native',
      files: [],
      scope: { availableYears: [] },
    }),
  });
  await empty.api.loadDownloadContract();
  assert.equal(empty.state.downloadState.value, 'ready');
  assert.equal(empty.state.downloadYears.value.length, 0);
  assert.equal(empty.state.downloadUrl.value, '');
  assert.equal(empty.state.downloadStatusText.value, '当前暂无可下载年份');
  empty.api.selectDownloadYear(1999);
  assert.equal(empty.state.year.value, 2026);

  const failed = createHome({
    fetchHook: async () => ({ ok: false, status: 503, async json() { return { error: '暂不可用' }; } }),
  });
  await failed.api.loadDownloadContract();
  assert.equal(failed.state.downloadState.value, 'error');
  assert.equal(failed.state.downloadYears.value.length, 0);
  assert.equal(failed.state.downloadUrl.value, '');
  assert.match(failed.state.downloadStatusText.value, /暂不可用/);
});

test('Home late old /api/files response never pollutes a newer result', async () => {
  let releaseFirst;
  let firstSignal = null;
  let call = 0;
  const home = createHome({
    fetchHook: async (url, init) => {
      const u = new URL(url, 'http://localhost');
      if (u.pathname !== '/api/files') throw new Error('unexpected');
      call += 1;
      if (call === 1) {
        firstSignal = init.signal;
        return await new Promise((resolve) => { releaseFirst = resolve; });
      }
      return listingResponse({
        precision: 'native',
        files: [{ year: 1999, bytes: 10, url: '/api/download?year=1999' }],
        scope: { availableYears: [1999] },
      });
    },
  });
  const first = home.api.loadDownloadContract();
  await waitFor(() => typeof releaseFirst === 'function', 'first files request pending');
  const second = home.api.loadDownloadContract();
  await second;
  assert.equal(firstSignal?.aborted, true, 'superseded request signal must be aborted');
  releaseFirst(listingResponse({
    precision: 'native',
    files: [{ year: 1960, bytes: 10, url: '/api/download?year=1960' }],
    scope: { availableYears: [1960] },
  }));
  await first;
  await new Promise((resolve) => setTimeout(resolve, 5));
  assert.equal(home.state.downloadState.value, 'ready');
  assert.equal(home.state.downloadYears.value.join(','), '1999');
  assert.equal(home.state.year.value, 2026);
  assert.equal(home.state.downloadUrl.value, '');
  home.api.selectDownloadYear(1960);
  assert.equal(home.state.year.value, 2026, 'late year must not become selectable');
});


function parseViewBox(text) {
  const nums = String(text || '').trim().split(/\s+/).map(Number);
  assert.equal(nums.length, 4, 'mapViewBox must contain four numbers');
  assert.ok(nums.every(Number.isFinite), 'mapViewBox numbers must be finite');
  return nums;
}

function assertMaritimePathsInsideViewBox(paths, viewBox) {
  assert.ok(Array.isArray(paths) && paths.length === 10, 'must project ten maritime paths');
  const [x, y, width, height] = viewBox;
  let points = 0;
  for (const d of paths) {
    assert.ok(typeof d === 'string' && d.startsWith('M') && d.length > 1, 'path must be non-empty');
    const nums = d.match(/-?\d+(?:\.\d+)?/g)?.map(Number) || [];
    assert.ok(nums.length > 0 && nums.length % 2 === 0, 'path coordinates must be finite pairs');
    points += nums.length / 2;
    for (let i = 0; i < nums.length; i += 2) {
      assert.ok(nums[i] >= x - 0.6 && nums[i] <= x + width + 0.6, `maritime x ${nums[i]} inside viewBox ${viewBox}`);
      assert.ok(nums[i + 1] >= y - 0.6 && nums[i + 1] <= y + height + 0.6, `maritime y ${nums[i + 1]} inside viewBox ${viewBox}`);
    }
  }
  return points;
}

test('Home real maritime VM: all ten real segments stay inside mapViewBox and layer is pointer-events none', () => {
  const source = fs.readFileSync(HOME_PATH, 'utf8');
  assert.match(source, /import \{ maritimePaths, maritimeSegments \} from '\.\.\/atlas\/maritime\.js'/);
  const home = createHome();
  assert.equal(maritimeSegments.length, 10);
  assert.equal(maritimeSegments.reduce((sum, segment) => sum + segment.length, 0), 199);
  assert.equal(home.api.maritimePathList.length, 10);
  assert.equal(assertMaritimePathsInsideViewBox(home.api.maritimePathList, parseViewBox(home.api.mapViewBox.value)), 199);
  assert.ok(Array.isArray(home.api.maritimeBounds) && home.api.maritimeBounds.every(Number.isFinite));
  home.state.features.value = [{ bounds: [500, 200, 900, 700] }];
  assert.equal(assertMaritimePathsInsideViewBox(home.api.maritimePathList, parseViewBox(home.api.mapViewBox.value)), 199,
    'ten segments remain inside viewBox when unioned with province bounds');
  const templateStart = source.indexOf('<template>');
  const templateEnd = source.lastIndexOf('</template>');
  const template = templateStart >= 0 && templateEnd > templateStart ? source.slice(templateStart + '<template>'.length, templateEnd) : '';
  const provincesAt = template.indexOf('class="provinces"');
  const maritimeAt = template.indexOf('class="maritime-layer"');
  assert.ok(provincesAt >= 0 && maritimeAt > provincesAt, 'maritime layer renders above provinces');
  assert.match(template, /class="maritime-layer"[^>]*aria-hidden="true"[^>]*pointer-events="none"/);
  assert.match(template, /v-for="\(maritimePath, index\) in maritimePathList"/);
  const style = source.match(/<style scoped>([\s\S]*?)<\/style>/)?.[1] || '';
  assert.match(style, /\.maritime-layer[^{]*\{[^}]*pointer-events:none/);
  assert.match(style, /\.maritime-layer path\{[^}]*stroke:#162b2b/);
});


test('Home reliable unit summary shows real administrative units for 1961/1999/2026', () => {
  const home = createHome();
  for (const [year, expected, special] of [
    [1961, { province: 31, prefecture: 268, county: 2125 }, 7],
    [1999, { province: 34, prefecture: 331, county: 2858 }, 30],
    [2026, { province: 34, prefecture: 333, county: 2845 }, 21],
  ]) {
    home.state.year.value = year;
    assert.equal(home.api.unitSummaryView.value.state, 'ready');
    assert.deepEqual({ ...home.api.unitSummaryLevels.value }, expected, `${year} must show legal administrative units, not record rows`);
    assert.equal(home.api.unitSpecialTotal.value, special);
  }
  const source = fs.readFileSync(HOME_PATH, 'utf8');
  assert.doesNotMatch(source, /result\.province|stats\.province|stats\.prefecture|stats\.county|stats\.scope000000|stats\.catalogueOnly/);
});

test('Home download format options follow the actual listing formats', async () => {
  const gpkgOnly = createHome({
    fetchHook: async () => listingResponse({
      precision: 'native',
      files: [{ year: 1999, bytes: 100, url: '/api/download?year=1999', formats: {} }],
      scope: { availableYears: [1999] },
    }),
  });
  await gpkgOnly.api.loadDownloadContract();
  gpkgOnly.api.selectDownloadYear(1999);
  assert.deepEqual(Array.from(gpkgOnly.api.downloadAvailableFormats.value), ['gpkg']);
  assert.equal(gpkgOnly.state.downloadUrl.value, '/api/download?year=1999&format=gpkg');
  gpkgOnly.state.format.value = 'shp';
  assert.equal(gpkgOnly.state.downloadUrl.value, '', 'unavailable format must not produce a download URL');

  const full = createHome({
    fetchHook: async () => listingResponse({
      precision: 'native',
      files: [{
        year: 1960,
        bytes: 200,
        url: '/api/download?year=1960',
        formats: {},
        whole: {
          version: 'layer-native-v1',
          precision: 'native',
          layers: ['province', 'prefecture', 'county', 'maritime'],
          indexSha256: 'a'.repeat(64),
          formats: {
            gpkg: { size: 200, sha256: 'b'.repeat(64), url: '/api/download?year=1960&format=gpkg' },
            shp: { size: 150, sha256: 'c'.repeat(64), url: '/api/download?year=1960&format=shp' },
            kml: { size: 140, sha256: 'd'.repeat(64), url: '/api/download?year=1960&format=kml' },
            geojson: { size: 130, sha256: 'e'.repeat(64), url: '/api/download?year=1960&format=geojson' },
          },
        },
      }],
      scope: { availableYears: [1960] },
    }),
  });
  await full.api.loadDownloadContract();
  full.api.selectDownloadYear(1960);
  assert.deepEqual(Array.from(full.api.downloadAvailableFormats.value), ['gpkg', 'shp', 'kml', 'geojson']);
  full.state.format.value = 'shp';
  assert.equal(full.state.downloadUrl.value, '/api/download?year=1960&format=shp');
});


test('Home real captured /api/files response: complete formats stay available and incomplete gpkg-only hides others', async () => {
  const full = createHome({
    fetchHook: async (url) => {
      const u = new URL(url, 'http://localhost');
      if (u.pathname !== '/api/files') throw new Error('unexpected');
      return listingResponse(REAL_FILES_RESPONSE);
    },
  });
  await full.api.loadDownloadContract();
  assert.equal(full.state.downloadState.value, 'ready');
  assert.equal(full.state.downloadYears.value.join(','), '1957,1958,1960,1961,1999');
  full.api.selectDownloadYear(1961);
  assert.deepEqual(Array.from(full.api.downloadAvailableFormats.value), ['gpkg', 'shp', 'kml', 'geojson']);
  full.state.format.value = 'shp';
  assert.equal(full.state.downloadUrl.value, '/api/download?year=1961&format=shp');

  const gpkgOnly = {
    precision: 'native',
    files: REAL_FILES_RESPONSE.files.map((row) => ({
      ...row,
      formats: {},
      whole: { ...(row.whole || {}), formats: { gpkg: row.whole.formats.gpkg } },
    })),
  };
  const partial = createHome({
    fetchHook: async (url) => {
      const u = new URL(url, 'http://localhost');
      if (u.pathname !== '/api/files') throw new Error('unexpected');
      return listingResponse(gpkgOnly);
    },
  });
  await partial.api.loadDownloadContract();
  partial.api.selectDownloadYear(1999);
  assert.deepEqual(Array.from(partial.api.downloadAvailableFormats.value), ['gpkg']);
  assert.equal(partial.state.downloadUrl.value, '/api/download?year=1999&format=gpkg');
  partial.state.format.value = 'shp';
  assert.equal(partial.state.downloadUrl.value, '');
});
