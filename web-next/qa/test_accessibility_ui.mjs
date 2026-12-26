/*
 * Accessibility shell/map regressions for the Atlas/Compare a11y candidate.
 * Static source contract only: no browser/network/private data required.
 * Run: node --test qa/test_accessibility_ui.mjs
 */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'

const read = (name) => fs.readFileSync(new URL(`../src/${name}`, import.meta.url), 'utf8')

test('App shell provides a focus-visible skip link targeting main content without changing routes', () => {
  const app = read('App.vue')
  const css = read('style.css')
  const template = app.match(/<template>([\s\S]*)<\/template>/)?.[1] || ''

  assert.match(template, /<a class="skip-link" href="#main-content"/)
  assert.match(template, /<main id="main-content" class="site-main" tabindex="-1">/)
  const skipIndex = template.indexOf('class="skip-link"')
  const headerIndex = template.indexOf('<header')
  assert.ok(skipIndex >= 0 && headerIndex > skipIndex, 'skip link must be the first shell control before header')
  assert.match(app, /function focusMainContent\(\)/)
  assert.match(app, /const main = document\.getElementById\('main-content'\)/)
  assert.match(app, /main\.focus\(\)/)
  assert.match(css, /\.skip-link\s*\{/)
  assert.match(css, /\.skip-link:focus,\s*\n\.skip-link:focus-visible\s*\{/)
  assert.match(css, /transform: translateY\(0\)/)
})

test('mobile menu Escape closes and restores focus to the menu toggle', () => {
  const app = read('App.vue')
  assert.match(app, /function closeMenu\(\{ restoreFocus = false \} = \{\}\)/)
  assert.match(app, /if \(restoreFocus\)[\s\S]*?menuToggle\.value\?\.focus\(\)/)
  assert.match(app, /function onDocumentKey\(event\) \{[\s\S]*?event\.key !== 'Escape' \|\| !menuOpen\.value \|\| event\.defaultPrevented[\s\S]*?closeMenu\(\{ restoreFocus: true \}\)/)
  assert.match(app, /:aria-expanded="menuOpen"/)
  assert.match(app, /aria-controls="site-menu"/)
})

test('Atlas MapCanvas exposes map features as keyboard-selectable buttons with ARIA and focused styling', () => {
  const canvas = read('atlas/MapCanvas.vue')
  const template = canvas.match(/<template>([\s\S]*)<\/template>/)?.[1] || ''
  const script = canvas.match(/<script setup>([\s\S]*?)<\/script>/)?.[1] || ''

  assert.match(template, /role="application"/)
  assert.match(template, /aria-label="行政区划地图，可拖拽平移、滚轮缩放、点击或按 Enter 选择区划"/)
  assert.match(template, /aria-describedby="map-canvas-instructions"/)
  assert.match(template, /id="map-canvas-instructions"/)
  assert.match(template, /:aria-label="unitAriaLabel\(item\)"/)
  assert.match(template, /:aria-pressed="item\.id === selectedId \? 'true' : 'false'"/)
  assert.match(template, /role="button"/)
  assert.match(template, /tabindex="0"/)
  assert.match(template, /@keydown="onUnitKeydown\(\$event, item\)"/)
  assert.match(template, /@focus="onUnitFocus\(item\.id\)"/)
  assert.match(template, /:d="item\.d"/, 'map geometry binding must stay unchanged')
  assert.match(script, /function onUnitKeydown\(event, item\)/)
  assert.match(script, /event\.key === 'Enter' \|\| event\.key === ' ' \|\| event\.key === 'Spacebar'/)
  assert.match(script, /emit\('select', item\.id\)/)
  assert.match(script, /const navKeys = \['ArrowRight', 'ArrowDown', 'ArrowLeft', 'ArrowUp', 'Home', 'End'\]/)
  assert.match(script, /defineExpose\(\{ fit, zoomIn, zoomOut, focusOn, resetView: fit, focusCanvas \}\)/)
  assert.match(canvas, /\.unit:focus-visible\s*\{[\s\S]*?stroke: #05635e;/)
})

test('Atlas detail drawer transfers focus when visible and restores it on close', () => {
  const atlas = read('views/Atlas.vue')
  const template = atlas.match(/<template>([\s\S]*)<\/template>/)?.[1] || ''
  assert.match(template, /<aside v-if="selected && !changesOpen" ref="detailPanel" class="detail" aria-label="区划详情" tabindex="-1">/)
  assert.match(atlas, /const detailVisible = computed\(\(\) => Boolean\(selected\.value\) && !changesOpen\.value\)/)
  assert.match(atlas, /watch\(\[detailVisible, \(\) => featureId\.value\][\s\S]*?detailVisible\.value/)
  assert.match(atlas, /if \(!panel\.contains\(document\.activeElement\)\) panel\.focus\(\{ preventScroll: true \}\)/)
  assert.match(atlas, /mapRef\.value\?\.focusCanvas\?\.\(\)/)
})

test('Compare map layers and features expose keyboard/ARIA semantics without changing geometry binding', () => {
  const compare = read('views/Compare.vue')
  const template = compare.match(/<template>([\s\S]*)<\/template>/)?.[1] || ''
  const script = compare.match(/<script setup>([\s\S]*?)<\/script>/)?.[1] || ''

  assert.match(template, /ref="mapElement" class="map"(?: :class="\{ 'has-basemap': basemapActive \}")? role="group"/)
  assert.match(template, /id="compare-map-instructions"/)
  assert.match(template, /<svg class="map-layer"[^>]*role="group"[^>]*:aria-label="`\$\{index \? to : year\} 年地图`"/)
  assert.match(template, /:d="shape\.path"/, 'map geometry binding must stay unchanged')
  assert.match(template, /role="button" tabindex="0"/)
  assert.match(template, /:aria-label="shapeAriaLabel\(shape, index\)"/)
  assert.match(template, /:aria-pressed="isShapeSelected\(shape\.feature, index\) \? 'true' : 'false'"/)
  assert.match(template, /@keydown="onShapeKeydown\(\$event, shape\.feature, index\)"/)
  assert.match(template, /<section class="details" aria-labelledby="compare-detail-heading">/)
  assert.match(template, /<h2 id="compare-detail-heading">区域信息<\/h2>/)
  assert.match(template, /ref="detailPanel" class="detail-panel" role="region" aria-label="所选区域信息" tabindex="-1"/)
  assert.match(script, /function shapeAriaLabel\(shape, sideIndex\)/)
  assert.match(script, /function onShapeKeydown\(event, feature, sideIndex\)/)
  assert.match(script, /watch\(\(\) => selectedDetailKey\(\)[\s\S]*?selectedDetailKey\(\) !== key/)
  assert.match(compare, /\.map-layer path:focus-visible\{outline:none;stroke:#05635e;stroke-width:2\.4\}/)
})
