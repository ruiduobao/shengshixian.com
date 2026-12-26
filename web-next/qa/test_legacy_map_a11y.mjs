/*
 * Lightweight regression for the only ported legacy MapCanvas hunk.
 * Static SFC checks only: no network, no browser, no build, no baseline writes.
 * Run: node --test qa/test_legacy_map_a11y.mjs
 */
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'

const source = readFileSync(fileURLToPath(new URL('../src/atlas/MapCanvas.vue', import.meta.url)), 'utf8')
const template = source.match(/<template>([\s\S]*?)<\/template>/)?.[1] || ''

test('baseline drill/click behavior from 7642fa6 remains intact', () => {
  assert.match(source, /defineEmits\(\['select', 'drill', 'hover', 'viewport-change'\]\)/)
  assert.match(source, /const CLICK_CONFIRM_MS = 240/)
  assert.match(source, /function onPathClick\(id, event\)/)
  assert.match(source, /function onPathDblClick\(id, event\)/)
  assert.match(source, /function clearPendingClick\(\)/)
  assert.match(template, /@click\.stop="onPathClick\(item\.id, \$event\)"/)
  assert.match(template, /@dblclick\.stop\.prevent="onPathDblClick\(item\.id, \$event\)"/)
  assert.match(template, /@dblclick="onDblClick"/)
})

test('ported per-unit accessible labels and visible outlines are present', () => {
  assert.match(source, /const LEVEL_ARIA = \{ province: '省级', prefecture: '地级', county: '县级' \}/)
  assert.match(source, /function unitAriaLabel\(item\)/)
  assert.match(source, /String\(item\?\.name \|\| item\?\.label \|\| ''\)\.trim\(\)/)
  assert.match(source, /String\(item\?\.code \|\| ''\)\.trim\(\)/)
  assert.match(source, /代码 \$\{code\}/)
  assert.match(template, /:aria-label="unitAriaLabel\(item\)"/)
  assert.match(template, /role="img"/)
  assert.match(template, /<title>\{\{ unitAriaLabel\(item\) \}\}<\/title>/)
  const svgOpen = template.match(/<svg class="map__svg"[^>]*>/)?.[0] || ''
  assert.ok(svgOpen, 'map svg must exist')
  assert.doesNotMatch(svgOpen, /aria-hidden="true"/, 'unit paths must be exposed when they carry labels')
  assert.match(template, /<g class="map__units">[\s\S]*?:aria-label="unitAriaLabel\(item\)"/)
  assert.match(source, /\.unit \{[\s\S]*?stroke: #8c826d;[\s\S]*?stroke-width: 0\.9;/)
})

test('no extra-field attribute endpoint/panel is introduced by the port', () => {
  assert.doesNotMatch(source, /native-feature-attributes|featureAttributes|AtlasFeatureAttributes|selectedProperties/)
  assert.doesNotMatch(source, /\bevolution\b/)
  assert.doesNotMatch(source, /v-html|innerHTML/)
  assert.doesNotMatch(source, /item\.properties|feature\.properties/)
})
