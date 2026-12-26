import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';
import { brotliCompressSync } from 'node:zlib';
import { build, loadConfigFromFile, normalizePath } from 'vite';
import worker from '../cloud/worker.mjs';
import { resolveUnitSummaryView as fullSummary } from '../src/atlas/unitCategorySummary.js';
import { resolveUnitSummaryView as homeSummary } from '../src/atlas/unitCategorySummaryHome.js';
import { generate, HOME_LOGIC_REL, LITE_DATA_REL } from '../tools/build_home_unit_summary.mjs';
import { resolveHomeMapHint } from '../tools/modulepreload_plugin.mjs';

const site = fileURLToPath(new URL('../', import.meta.url));
const read = relative => fs.readFileSync(path.join(site, relative), 'utf8');
const mapHref = '/home/map/2026.json';

function setEnv(key, value) {
  if (value === undefined) delete process.env[key];
  else process.env[key] = value;
}

async function loadStartupPlugin(mode, mapRoot) {
  const keys = ['CTAMAP_PRELOAD', 'CTAMAP_HOME_MAP_ROOT'];
  const previous = keys.map(key => process.env[key]);
  setEnv(keys[0], mode);
  setEnv(keys[1], mapRoot);
  try {
    const { config } = await loadConfigFromFile(
      { command: 'build', mode: 'production' }, path.join(site, 'vite.config.js'),
      site, 'silent', undefined, 'runner'
    );
    const plugin = config.plugins.find(({ name }) => name === 'ctamap:modulepreload');
    assert.ok(plugin);
    return plugin;
  } finally {
    keys.forEach((key, index) => setEnv(key, previous[index]));
  }
}

test('home summary exactly matches full nationwide results across 78 years', () => {
  const { liteModule, logicModule, lite } = generate();
  assert.equal(read(LITE_DATA_REL), liteModule);
  assert.equal(read(HOME_LOGIC_REL), logicModule);
  assert.equal(Object.keys(lite.years).length, 78);
  for (let year = 1949; year <= 2026; year += 1) {
    const query = { year, level: 'all', scope: 'all' };
    const actual = homeSummary(query);
    assert.equal(actual.state, 'ready', String(year));
    assert.deepEqual(actual, fullSummary(query), String(year));
  }
  assert.equal(homeSummary({ year: 2026, scope: '110000' }).state, 'unavailable');
  assert.equal(fullSummary({ year: 2026, scope: '110000' }).state, 'ready');
  assert.match(read('src/views/Home.vue'), /import\('\.\.\/atlas\/unitCategorySummaryHome\.js'\)/);
  assert.match(read('src/components/UnitCountSummary.vue'), /from '\.\.\/atlas\/unitCategorySummary\.js'/);
});

test('real Vite config produces a route-gated, CSP-safe preload in the shared Worker shell', async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'ctamap-startup-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const maps = path.join(root, 'maps');
  fs.mkdirSync(maps);
  fs.mkdirSync(path.join(root, 'src'));
  fs.writeFileSync(path.join(root, 'index.html'), read('index.html'));
  fs.writeFileSync(path.join(root, 'src/main.js'), `
globalThis.boot = true;
globalThis.home = () => import(${JSON.stringify(normalizePath(path.join(site, HOME_LOGIC_REL)))});
globalThis.atlas = () => import(${JSON.stringify(normalizePath(path.join(site, 'src/atlas/unitCategorySummary.js')))});
`);

  const verifyMap = () => resolveHomeMapHint({ year: 2026, roots: [maps] });
  assert.equal(verifyMap(), null);
  fs.writeFileSync(path.join(maps, '2026.json'), '{"year":2025,"provinces":[{}]}');
  assert.equal(verifyMap(), null);
  fs.writeFileSync(path.join(maps, '2026.json'), '{"year":2026,"provinces":[{}]}');
  assert.equal(verifyMap(), mapHref);
  const plugin = await loadStartupPlugin(undefined, maps);
  const main = path.join(fs.realpathSync(root), 'src', 'main.js');
  plugin.configResolved({ root });
  assert.ok(plugin.transform('', main)?.includes(mapHref), 'loaded config must enable the fixture map preload');
  const entryOnly = await loadStartupPlugin('entry', maps);
  entryOnly.configResolved({ root });
  assert.equal(entryOnly.transform('', main), undefined);

  const { output } = await build({
    root, configFile: false, publicDir: false, plugins: [plugin], logLevel: 'silent',
    build: { write: false, modulePreload: { polyfill: false } }
  });
  const html = output.find(file => file.fileName === 'index.html').source;
  const entry = output.find(file => file.isEntry);
  assert.ok(entry.code.includes(mapHref), `missing map preload in ${entry.moduleIds.join(', ')}`);
  assert.equal(output.filter(file => file.fileName.endsWith('.html')).length, 1);
  assert.equal(html.match(/rel="modulepreload"/g)?.length, 1);
  assert.ok(html.includes(`href="/${entry.fileName}"`));
  assert.ok(!html.includes(mapHref));
  assert.ok(!/<script\b(?![^>]*\bsrc=)[^>]*>/i.test(html));
  const home = output.find(file => file.facadeModuleId?.endsWith(`/${HOME_LOGIC_REL}`));
  const full = output.find(file => file.facadeModuleId?.endsWith('/src/atlas/unitCategorySummary.js'));
  assert.ok(home && full);
  assert.ok(home.moduleIds.some(id => id.endsWith(`/${LITE_DATA_REL}`)));
  assert.ok(full.moduleIds.some(id => id.endsWith('/src/data/unit-category-summary.js')));
  // Homepage keeps only the query path: no display-only registry, no classifier.
  assert.ok(full.moduleIds.some(id => id.endsWith('/src/atlas/displayCarriers.js')));
  assert.equal(home.moduleIds.some(id => id.includes('displayCarriers')), false);
  assert.doesNotMatch(home.code, /displayCarriers|isDisplayOnlyPrefecture|classifyUnitFeature|summarizeUnitFeatures/);
  assert.deepEqual(home.imports, []);
  assert.equal(entry.moduleIds.some(id => id.includes('unit-category-summary')), false);
  const raw = code => Buffer.byteLength(code);
  const br = code => brotliCompressSync(code).length;
  t.diagnostic(`summary raw ${raw(full.code)} -> ${raw(home.code)} B; Brotli ${br(full.code)} -> ${br(home.code)} B`);
  assert.ok(raw(home.code) < raw(full.code) / 10);

  const fetched = [];
  const assets = { async fetch(request) {
    const pathname = new URL(request.url).pathname;
    fetched.push(pathname);
    return new Response(pathname === '/' ? html : 'route-specific template', {
      headers: { 'Content-Type': 'text/html' }
    });
  } };
  function runEntry(pathname, existingLink) {
    const links = [];
    const context = vm.createContext({
      location: { pathname },
      document: {
        querySelector(selector) {
          assert.equal(selector, `link[rel="preload"][as="fetch"][href="${mapHref}"]`);
          return existingLink;
        },
        createElement(tag) { assert.equal(tag, 'link'); return {}; },
        head: { appendChild(link) { assert.equal(context.boot, undefined); links.push(link); } }
      }
    });
    vm.runInContext(entry.code, context);
    assert.equal(context.boot, true);
    return links;
  }
  assert.deepEqual(runEntry('/', { href: mapHref }), []);
  for (const route of ['/', '/atlas/', '/changes/', '/download/']) {
    const response = await worker.fetch(new Request(`https://www.shengshixian.com${route}`), { ASSETS: assets });
    assert.equal(response.status, 200);
    assert.equal(await response.text(), html);
    assert.deepEqual(runEntry(route), route === '/'
      ? [{ rel: 'preload', as: 'fetch', crossOrigin: 'anonymous', href: mapHref }] : []);
  }
  assert.deepEqual(fetched, ['/', '/', '/', '/']);
});
