/*
 * RegionExportLazy + master-preservation regressions (source-level, no build).
 * Covers:
 * - Atlas.vue / Compare.vue use the lazy RegionExport wrapper (no eager RegionExport import);
 * - wrapper dynamically imports RegionExport.vue and forwards props/hideTrigger/openTrigger;
 * - RegionExport.vue exposes hideTrigger/openTrigger and its trigger v-if guard;
 * - master's event entry (AtlasEventLinks), drilldown (onMapDrill/backFromDrill) and
 *   native version protection (nativeContractState/scopeMatchesNativeResult/rootVersion) stay intact.
 * Run: node --test qa/test_region_export_lazy.mjs
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';

const read = (rel) => fs.readFileSync(new URL(`../src/${rel}`, import.meta.url), 'utf8');

const atlas = read('views/Atlas.vue');
const compare = read('views/Compare.vue');
const lazy = read('components/RegionExportLazy.vue');
const regionExport = read('components/RegionExport.vue');

test('Atlas/Compare import RegionExportLazy instead of eager RegionExport.vue', () => {
  assert.match(atlas, /import RegionExport from '\.\.\/components\/RegionExportLazy\.vue'/);
  assert.doesNotMatch(atlas, /import RegionExport from '\.\.\/components\/RegionExport\.vue'/);
  assert.match(compare, /import RegionExport from '\.\.\/components\/RegionExportLazy\.vue'/);
  assert.doesNotMatch(compare, /import RegionExport from '\.\.\/components\/RegionExport\.vue'/);
  // template still renders the component
  assert.match(atlas, /<RegionExport\s/);
  assert.match(compare, /<RegionExport\s/);
});

test('RegionExportLazy dynamically loads RegionExport.vue and forwards trigger props', () => {
  assert.match(lazy, /await import\('\.\/RegionExport\.vue'\)/);
  assert.match(lazy, /shallowRef\(null\)/);
  assert.match(lazy, /hideTrigger|hide-trigger/);
  for (const prop of ['year', 'level', 'province', 'featureId', 'selectedOnly', 'feature']) {
    assert.match(lazy, new RegExp(`${prop}:\\s*\\{`), `missing prop ${prop}`);
  }
  assert.match(lazy, /:hide-trigger="true"/);
  assert.match(lazy, /:open-trigger="openTrigger"/);
  assert.match(lazy, /openTrigger\.value \+= 1/);
  assert.match(lazy, /if \(opening\.value\) return/);
  assert.match(lazy, /\.re-trigger/);
  assert.match(lazy, /selectedOnly \? '下载' : '导出当前范围'/);
});

test('RegionExport.vue supports hideTrigger/openTrigger without changing default usage', () => {
  assert.match(regionExport, /hideTrigger: \{ type: Boolean, default: false \}/);
  assert.match(regionExport, /openTrigger: \{ type: Number, default: 0 \}/);
  assert.match(regionExport, /watch\(\(\) => props\.openTrigger/);
  assert.match(regionExport, /if \(Number\(value\) > 0\) show\(\)/);
  assert.match(regionExport, /v-if="!hideTrigger"[^>]*class="re-trigger"/);
});

test('master event entry, drilldown and native version protection preserved in Atlas.vue', () => {
  // new event entry (fbdce08/10654c9)
  assert.match(atlas, /import AtlasEventLinks from '\.\.\/components\/AtlasEventLinks\.vue'/);
  assert.match(atlas, /<AtlasEventLinks/);
  // drilldown
  assert.match(atlas, /function onMapDrill\(/);
  assert.match(atlas, /function backFromDrill\(/);
  assert.match(atlas, /@drill="onMapDrill"/);
  assert.match(atlas, /drillParent/);
  assert.match(atlas, /drillResolution/);
  // version protection
  assert.match(atlas, /function nativeContractState\(/);
  assert.match(atlas, /function scopeMatchesNativeResult\(/);
  assert.match(atlas, /rootVersion/);
  assert.match(atlas, /nativeContractStateName/);
});

test('Atlas search recovery markers stay present alongside the port', () => {
  assert.match(atlas, /searchRemoteErrorVisible/);
  assert.match(atlas, /searchPending/);
  assert.match(atlas, /function retrySearch\(/);
  assert.match(atlas, /data-testid="atlas-search-error"/);
  assert.match(atlas, /data-testid="atlas-search-loading"/);
  assert.match(atlas, /data-testid="atlas-search-empty"/);
});
