/*
 * Legacy remainder port source regressions (no build, base 0eb7906 / web-next == 933704b).
 * Covers the low-conflict unique remainders migrated from 2920454 and cf7a4d6:
 * - Atlas.vue: lazy Changes component (cf7a4d6) + legend/aria swatches (2920454);
 *   keeps AtlasEventLinks event entry, drilldown and native version protection.
 * - MapCanvas.vue: lazy AtlasBasemap/satelliteSources (cf7a4d6) + per-unit aria/title/stroke
 *   (2920454) while keeping master's drill double-click flow.
 * - Editor.vue: async loading/error components with in-page retry (cf7a4d6).
 * - e2e asset qa/e2e/editor_async_loading_test.py (cf7a4d6) is present.
 * Run: node --test qa/test_legacy_remainder.mjs
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';

const read = (rel) => fs.readFileSync(new URL(`../${rel}`, import.meta.url), 'utf8');
const exists = (rel) => fs.existsSync(new URL(`../${rel}`, import.meta.url));

const atlas = read('src/views/Atlas.vue');
const map = read('src/atlas/MapCanvas.vue');
const editor = read('src/views/Editor.vue');

test('Atlas.vue: Changes.vue is lazy (cf7a4d6) and legend a11y/swatches migrated (2920454)', () => {
  assert.match(atlas, /import \{ computed, defineAsyncComponent, nextTick, onBeforeUnmount, onMounted, ref, watch \} from 'vue'/);
  assert.doesNotMatch(atlas, /import Changes from '\.\/Changes\.vue'/);
  assert.match(atlas, /const Changes = typeof defineAsyncComponent === 'function'/);
  assert.match(atlas, /defineAsyncComponent\(\(\) => import\('\.\/Changes\.vue'\)\)/);
  assert.match(atlas, /: 'Changes'/);
  assert.match(atlas, /<Changes/);

  assert.match(atlas, /<div class="rail__legend" role="group" aria-label="图例">/);
  assert.match(atlas, /legend__swatch--boundary/);
  assert.match(atlas, /legend__swatch--maritime/);
  assert.match(atlas, /十段线（参考）/);
  assert.match(atlas, /\.legend__swatch--boundary \{/);
  assert.match(atlas, /\.legend__swatch--maritime \{/);
  assert.match(atlas, /background: #e9e3d5;\n  border: 1px solid #8c826d;/);
});

test('Atlas.vue: master event entry, drilldown and version protection preserved', () => {
  assert.match(atlas, /import AtlasEventLinks from '\.\.\/components\/AtlasEventLinks\.vue'/);
  assert.match(atlas, /<AtlasEventLinks/);
  assert.match(atlas, /function onMapDrill\(/);
  assert.match(atlas, /function backFromDrill\(/);
  assert.match(atlas, /@drill="onMapDrill"/);
  assert.match(atlas, /drillParent/);
  assert.match(atlas, /drillResolution/);
  assert.match(atlas, /function nativeContractState\(/);
  assert.match(atlas, /function scopeMatchesNativeResult\(/);
  assert.match(atlas, /rootVersion/);
});

test('MapCanvas.vue: basemap modules lazy-loaded (cf7a4d6) and drill flow preserved', () => {
  assert.match(map, /import \{ computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, shallowRef, watch \} from 'vue'/);
  assert.doesNotMatch(map, /import AtlasBasemap from '\.\/AtlasBasemap\.vue'/);
  assert.doesNotMatch(map, /import \{ atlasSatelliteSources \} from '\.\.\/editor\/satelliteSources\.js'/);
  assert.match(map, /import\('\.\/AtlasBasemap\.vue'\)/);
  assert.match(map, /import\('\.\.\/editor\/satelliteSources\.js'\)/);
  assert.match(map, /function loadBasemapModules\(\)/);
  assert.match(map, /const basemapComponent = shallowRef\(null\)/);
  assert.match(map, /const basemapSources = ref\(\[\]\)/);
  assert.match(map, /basemapLoadError/);
  assert.match(map, /:is="basemapComponent"/);
  assert.match(map, /v-for="source in basemapSources"/);
  assert.match(map, /watch\(basemapEnabled, \(enabled\) => \{/);

  // master drill flow untouched
  assert.match(map, /const emit = defineEmits\(\['select', 'drill', 'hover', 'viewport-change'\]\)/);
  assert.match(map, /function onPathDblClick\(/);
  assert.match(map, /emit\('drill', id\)/);
  assert.match(map, /@click\.stop="onPathClick\(item\.id, \$event\)"/);
  assert.match(map, /@dblclick\.stop\.prevent="onPathDblClick\(item\.id, \$event\)"/);
});

test('MapCanvas.vue: per-unit aria/title and stroke contrast migrated (2920454)', () => {
  assert.match(map, /const LEVEL_ARIA = \{ province: '省级', prefecture: '地级', county: '县级' \}/);
  assert.match(map, /function unitAriaLabel\(item\)/);
  assert.match(map, /:aria-label="unitAriaLabel\(item\)"/);
  assert.match(map, /role="img"/);
  assert.match(map, /<title>\{\{ unitAriaLabel\(item\) \}\}<\/title><\/path>/);
  assert.doesNotMatch(map, /<svg class="map__svg"[^>]*aria-hidden="true"/);
  assert.match(map, /\.unit \{\n  fill: var\(--unit-fill, #e8e2d4\);\n  stroke: #8c826d;\n  stroke-width: 0\.9;/);
});

test('Editor.vue: async loading/error components with retry (cf7a4d6) and e2e asset present', () => {
  assert.match(editor, /const EDITOR_LOAD_DELAY_MS = 0/);
  assert.match(editor, /const EDITOR_LOAD_TIMEOUT_MS = 20000/);
  assert.match(editor, /function createEditorLoadingComponent\(label\)/);
  assert.match(editor, /function createEditorLoadErrorComponent\(label, retry\)/);
  assert.match(editor, /defineAsyncComponent\(\{/);
  assert.match(editor, /loadingComponent: AttributeLoading/);
  assert.match(editor, /errorComponent: AttributeLoadError/);
  assert.match(editor, /suspensible: false/);
  assert.match(editor, /'data-editor-async-state': 'loading'/);
  assert.match(editor, /'data-editor-async-state': 'error'/);
  assert.match(editor, /'data-editor-retry': label/);
  assert.match(editor, /window\.location\.reload\(\)/);

  assert.equal(exists('qa/e2e/editor_async_loading_test.py'), true);
  const e2e = read('qa/e2e/editor_async_loading_test.py');
  assert.match(e2e, /data-editor-async-state/);
  assert.match(e2e, /data-editor-retry/);
});
