import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { imageBlob } from '../src/export/images.js'

// Exercise the component's actual setup functions with a minimal in-memory DOM.
const source = await readFile(new URL('../src/components/RegionExport.vue', import.meta.url), 'utf8')
const script = source.match(/<script setup>([\s\S]*?)<\/script>/)[1].replace(/^import .*$/gm, '')
let downloaded
let collection
const makeComponent = new Function('defineProps', 'computed', 'ref', 'watch', 'onBeforeUnmount', 'nextTick', 'imageBlob', 'kmlBlob', 'shpBlob', 'fetch', 'document', 'URL', 'setTimeout', `${script}\nreturn { cleanFeature, exportSelected, exportRegion, selectedFeature, scope, format, message };`)
const props = { year: 2020, level: 'county', province: '440000', featureId: 'chosen', selectedOnly: true }
const document = { body: { appendChild() {} }, createElement() { return { click() {}, remove() {} } } }
const url = { createObjectURL(blob) { downloaded = blob; return 'blob:test' }, revokeObjectURL() {} }
const component = makeComponent(() => props, fn => ({ get value() { return fn() } }), value => ({ value }), () => {}, () => {}, fn => fn(), imageBlob, () => { throw Error('unexpected KML') }, () => { throw Error('unexpected SHP') }, async () => ({ ok: true, json: async () => collection }), document, url, () => {})
const feature = geometry => ({ type: 'Feature', properties: { featureId: 'chosen', name: '测试区', code: '440399' }, geometry })

for (const geometry of [null, { type: 'Polygon', coordinates: [] }, { type: 'MultiPolygon', coordinates: [[]] }]) {
  const cleaned = component.cleanFeature(feature(geometry))
  assert.equal(cleaned.geometry, null)
  component.selectedFeature.value = cleaned
  await component.exportSelected('geojson')
  const result = JSON.parse(await downloaded.text()).features[0]
  assert.equal(result.geometry, null)
  assert.equal(result.properties.name, '测试区')
  await component.exportSelected('csv')
  assert.match(await downloaded.text(), /测试区/)
  for (const format of ['svg', 'jpg', 'kml', 'shp']) {
    downloaded = null
    await component.exportSelected(format)
    assert.equal(downloaded, null)
    assert.match(component.message.value, /没有边界几何/)
  }
}

// An unrelated malformed feature must not block a selected-only range export.
collection = { type: 'FeatureCollection', features: [feature(null), { type: 'Feature', properties: { featureId: 'other' }, geometry: { type: 'Point', coordinates: [1, 2] } }] }
component.scope.value = 'selected'
component.format.value = 'geojson'
await component.exportRegion()
assert.equal(JSON.parse(await downloaded.text()).features[0].geometry, null)

// Wide and tall polygons: every projected SVG path vertex remains in the viewBox.
for (const ring of [
  [[100, 35], [110, 35], [110, 35.01], [100, 35.01], [100, 35]],
  [[105, 30], [105.01, 30], [105.01, 40], [105, 40], [105, 30]]
]) {
  const svg = await (await imageBlob(feature({ type: 'Polygon', coordinates: [ring] }), 'svg')).text()
  const [x, y, w, h] = svg.match(/viewBox="([^"]+)"/)[1].split(' ').map(Number)
  const path = svg.match(/<path d="([^"]+)"/)[1]
  const points = [...path.matchAll(/[ML](-?[\d.]+) (-?[\d.]+)/g)]
  assert.equal(points.length, 4)
  for (const [, sx, sy] of points) {
    assert.ok(+sx >= x && +sx <= x + w && +sy >= y && +sy <= y + h, 'projected vertex outside viewBox')
  }
  assert.ok(w / h >= 0.249 && w / h <= 4.001)
}
console.log('PASS empty geometries, attributes, selected scope, and wide/tall SVG bounds')
