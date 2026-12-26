/*
 * Unit test for tools/modulepreload_plugin.mjs (no network, no browser).
 *
 * Run: node --test qa/test_modulepreload_plugin.mjs
 *
 * Pins the contract that matters for the perf fix: hints are derived from the
 * build bundle (so hrefs always exist), deduped against the HTML, inserted
 * before the entry module script, and switchable off.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { modulepreloadPlugin } from '../tools/modulepreload_plugin.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, '..');

function chunk(fileName, extra = {}) {
  return { type: 'chunk', fileName, imports: [], isEntry: false, ...extra };
}

function bundle() {
  const entry = chunk('assets/index-AAA.js', {
    isEntry: true,
    facadeModuleId: path.join(ROOT, 'src/main.js').replace(/\\/g, '/'),
  });
  const home = chunk('assets/Home-BBB.js', {
    facadeModuleId: path.join(ROOT, 'src/views/Home.vue').replace(/\\/g, '/'),
    imports: ['assets/index-AAA.js', 'assets/api-CCC.js', 'assets/publicErrors-DDD.js'],
  });
  const api = chunk('assets/api-CCC.js', { imports: ['assets/index-AAA.js'] });
  const errors = chunk('assets/publicErrors-DDD.js');
  const atlas = chunk('assets/Atlas-EEE.js', {
    facadeModuleId: path.join(ROOT, 'src/views/Atlas.vue').replace(/\\/g, '/'),
    imports: ['assets/index-AAA.js'],
  });
  const files = { [entry.fileName]: entry, [home.fileName]: home, [api.fileName]: api, [errors.fileName]: errors, [atlas.fileName]: atlas };
  // Static assets (css) must be ignored by the plugin.
  files['assets/index-AAA.css'] = { type: 'asset', fileName: 'assets/index-AAA.css' };
  return files;
}

function run(mode, html, opts = {}) {
  const plugin = modulepreloadPlugin({ view: 'Home', mode, ...opts });
  const handler = plugin.transformIndexHtml.handler;
  return handler(html, { bundle: bundle() });
}

const BASE_HTML = [
  '<!doctype html>',
  '<html><head>',
  '<title>t</title>',
  '</head><body><div id="app"></div>',
  '<script type="module" crossorigin src="/assets/index-AAA.js"></script>',
  '<link rel="stylesheet" crossorigin href="/assets/index-AAA.css">',
  '</body></html>',
].join('\n');

test('entry mode preloads only the entry chunk, before the module script', () => {
  const out = run('entry', BASE_HTML);
  const tags = out.match(/<link rel="modulepreload"[^>]*>/g) || [];
  assert.equal(tags.length, 1);
  assert.equal(tags[0], '<link rel="modulepreload" crossorigin href="/assets/index-AAA.js">');
  assert.ok(out.indexOf('modulepreload') < out.indexOf('<script type="module"'));
  // Structure preserved: single module script, stylesheet untouched, no noscript damage.
  assert.equal((out.match(/<script type="module"/g) || []).length, 1);
  assert.ok(out.includes('<link rel="stylesheet" crossorigin href="/assets/index-AAA.css">'));
  assert.ok(out.startsWith('<!doctype html>\n<html><head>'));
});

test('entry+route mode adds Home and its static imports, never Atlas', () => {
  const out = run('entry+route', BASE_HTML);
  const hrefs = (out.match(/href="\/assets\/[^"]+"/g) || []);
  for (const want of ['index-AAA.js', 'Home-BBB.js', 'api-CCC.js', 'publicErrors-DDD.js']) {
    assert.equal(hrefs.filter((h) => h.includes(want)).length, 1, `${want} preloaded exactly once`);
  }
  assert.ok(!out.includes('Atlas-EEE.js'), 'non-first-screen route is not preloaded');
  assert.ok(!out.includes('index-AAA.css"><link'), 'css is not turned into a modulepreload');
});

test('off mode leaves HTML byte-identical', () => {
  assert.equal(run('off', BASE_HTML), BASE_HTML);
  assert.equal(run('entry', BASE_HTML, { enabled: false }).includes('modulepreload'), false);
});

test('existing hints are not duplicated', () => {
  const html = BASE_HTML.replace(
    '<script type="module"',
    '<link rel="modulepreload" crossorigin href="/assets/index-AAA.js">\n<script type="module"'
  );
  const out = run('entry', html);
  assert.equal(out, html);
});

test('missing bundle leaves HTML untouched', () => {
  const plugin = modulepreloadPlugin({ view: 'Home', mode: 'entry' });
  assert.equal(plugin.transformIndexHtml.handler(BASE_HTML, {}), BASE_HTML);
  assert.equal(plugin.apply, 'build');
});
