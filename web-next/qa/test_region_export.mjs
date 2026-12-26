import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { imageBlob } from '../src/export/images.js'
import { kmlBlob } from '../src/export/kml.js'
import { shpBlob } from '../src/export/shp.js'
import { fetchFeatures, fetchNativeFeatures, isAbortError } from '../src/atlas/api.js'

// Exercise the component's actual setup functions with a minimal in-memory DOM.
const source = await readFile(new URL('../src/components/RegionExport.vue', import.meta.url), 'utf8')
const script = source.match(/<script setup>([\s\S]*?)<\/script>/)[1].replace(/^import .*$/gm, '')
const fields = ['featureId', 'code', 'name', 'level', 'provinceCode', 'provinceName', 'year', 'kind']
let downloaded
let downloadedName
let requestHandler = async () => { throw new Error('unexpected fetch') }
const requests = []

// The component now loads original-precision geometry through api.js's native
// endpoint; intercept fetch globally so this QA stays offline and deterministic.
globalThis.fetch = async (url) => {
  const parsed = new URL(String(url), 'https://qa.example')
  requests.push({ pathname: parsed.pathname, query: Object.fromEntries(parsed.searchParams) })
  return requestHandler(parsed.pathname, parsed.searchParams)
}

const makeComponent = new Function(
  'defineProps', 'computed', 'ref', 'watch', 'onBeforeUnmount', 'nextTick', 'imageBlob', 'kmlBlob', 'shpBlob', 'fetch', 'document', 'URL', 'setTimeout', 'fetchFeatures', 'fetchNativeFeatures', 'isAbortError',
  `${script}\nreturn { validateGeometry, validateFeature, pickProperties, exportSelected, exportRegion, selectedFeature, scope, format, message };`
)

function createComponent(overrides = {}) {
  const props = { year: 2020, level: 'county', province: '440000', featureId: 'chosen', selectedOnly: true, feature: null, ...overrides }
  const document = {
    activeElement: null,
    body: { appendChild() {} },
    createElement() {
      const link = { click() {}, remove() {} }
      Object.defineProperty(link, 'download', {
        get() { return downloadedName },
        set(value) { downloadedName = value }
      })
      return link
    }
  }
  const url = { createObjectURL(blob) { downloaded = blob; return 'blob:test' }, revokeObjectURL() {} }
  const component = makeComponent(
    () => props,
    fn => ({ get value() { return fn() } }),
    value => ({ value }),
    () => {},
    () => {},
    fn => fn(),
    imageBlob,
    kmlBlob,
    shpBlob,
    async () => { throw new Error('unexpected direct fetch') },
    document,
    url,
    () => {},
    fetchFeatures,
    fetchNativeFeatures,
    isAbortError
  )
  return { component, props }
}

function response(payload, status = 200) {
  return { ok: status >= 200 && status < 300, status, json: async () => payload }
}

function nativeResponse(params, features, { precision = 'native' } = {}) {
  return response({
    type: 'FeatureCollection',
    year: Number(params.get('year')),
    level: params.get('level'),
    province: params.get('province'),
    precision,
    features
  })
}

const feature = ({ featureId = 'chosen', year = 2020, geometry = null, extra = {} } = {}) => ({
  type: 'Feature',
  properties: {
    featureId,
    code: '440399',
    name: '测试区',
    level: 'county',
    provinceCode: '440000',
    provinceName: '广东省',
    year,
    kind: 'county',
    ...extra
  },
  geometry
})

for (const [index, geometry] of [null, { type: 'Polygon', coordinates: [] }, { type: 'MultiPolygon', coordinates: [[]] }].entries()) {
  const currentYear = 2020 + index
  const { component } = createComponent({ year: currentYear, featureId: 'chosen' })
  requestHandler = async (pathname, params) => {
    assert.equal(pathname, '/api/native-features')
    assert.equal(params.get('featureId'), 'chosen')
    return nativeResponse(params, [feature({ year: currentYear, geometry })])
  }
  downloaded = null
  await component.exportSelected('geojson')
  assert.ok(downloaded, 'expected empty-geometry GeoJSON export')
  const result = JSON.parse(await downloaded.text()).features[0]
  assert.equal(result.geometry, null)
  assert.equal(result.properties.name, '测试区')
  assert.deepEqual(Object.keys(result.properties), fields)
  downloaded = null
  await component.exportSelected('csv')
  assert.match(await downloaded.text(), /测试区/)
  for (const format of ['svg', 'jpg', 'kml', 'shp']) {
    downloaded = null
    await component.exportSelected(format)
    assert.equal(downloaded, null)
    assert.match(component.message.value, /无几何/)
  }
}

// A selected-only range export still returns the selected feature.
{
  const year = 2023
  const { component } = createComponent({ year, featureId: 'chosen', selectedOnly: false })
  requestHandler = async (pathname, params) => {
    assert.equal(pathname, '/api/native-features')
    assert.equal(params.get('year'), String(year))
    assert.equal(params.get('level'), 'county')
    assert.equal(params.get('province'), '440000')
    assert.equal(params.get('featureId'), 'chosen')
    return nativeResponse(params, [feature({ year, geometry: null })])
  }
  component.scope.value = 'selected'
  component.format.value = 'geojson'
  downloaded = null
  await component.exportRegion()
  assert.ok(downloaded, 'expected selected range GeoJSON export')
  const payload = JSON.parse(await downloaded.text())
  assert.equal(payload.features.length, 1)
  assert.equal(payload.features[0].geometry, null)
  assert.equal(payload.features[0].properties.featureId, 'chosen')
  assert.equal(downloadedName, `CTAmap_${year}_county_440000_selected.geojson`)
  assert.match(component.message.value, /已生成 1 个区划/)
}

// Replay a real selected-feature export: preserve every coordinate digit and
// only the eight public properties (never leak internal service fields).
{
  const year = 2024
  const featureId = 'precise'
  const coordinates = [[
    [113.12345678901234, 22.98765432109876],
    [113.22345678901234, 22.98765432109876],
    [113.22345678901234, 23.08765432109876],
    [113.12345678901234, 23.08765432109876],
    [113.12345678901234, 22.98765432109876]
  ]]
  const geometry = { type: 'Polygon', coordinates }
  const extras = { _internal: 'secret-internal', rawGeometry: 'leak-me', center: [1, 2], id: 'internal-id' }
  const { component } = createComponent({ year, featureId })
  requestHandler = async (pathname, params) => {
    assert.equal(pathname, '/api/native-features')
    assert.equal(params.get('featureId'), featureId)
    return nativeResponse(params, [feature({ featureId, year, geometry, extra: extras })])
  }
  downloaded = null
  await component.exportSelected('geojson')
  assert.ok(downloaded, `expected selected GeoJSON export: ${component.message.value}`)
  const raw = await downloaded.text()
  const result = JSON.parse(raw).features[0]
  assert.deepEqual(result.geometry, geometry)
  assert.deepEqual(result.geometry.coordinates, coordinates)
  assert.deepEqual(Object.keys(result.properties), fields)
  assert.equal(result.properties.featureId, featureId)
  assert.equal(result.properties.name, '测试区')
  assert.equal(result.properties.provinceName, '广东省')
  assert.ok(!raw.includes('secret-internal') && !raw.includes('leak-me') && !raw.includes('_internal'))
  assert.equal(downloadedName, `CTAmap_测试区_${year}_440399.geojson`)

  downloaded = null
  await component.exportSelected('csv')
  const csv = await downloaded.text()
  const csvLines = csv.replace(/^\ufeff/, '').trimEnd().split('\r\n')
  assert.equal(csvLines.length, 2)
  assert.equal(csvLines[0], fields.map(field => `"${field}"`).join(','))
  assert.match(csvLines[1], /"测试区"/)
  assert.ok(!csv.includes('secret-internal') && !csv.includes('leak-me'))

  downloaded = null
  await component.exportSelected('kml')
  assert.ok(downloaded, 'expected selected KML export')
  const kml = await downloaded.text()
  assert.match(kml, /113\.12345678901234,22\.98765432109876/)
  assert.ok(!kml.includes('secret-internal') && !kml.includes('leak-me'))
  assert.equal(downloadedName, `CTAmap_测试区_${year}_440399.kml`)

  downloaded = null
  await component.exportSelected('shp')
  assert.ok(downloaded && downloaded.size > 0, 'expected selected SHP ZIP export')
  assert.match(downloadedName, /\.zip$/)
  assert.match(component.message.value, /原始精度几何/)
}

// A failed original-geometry service must refuse any fake download.
{
  const year = 2025
  const { component } = createComponent({ year, featureId: 'fail-precision' })
  requestHandler = async (pathname, params) => {
    assert.equal(pathname, '/api/native-features')
    return nativeResponse(params, [feature({
      featureId: 'fail-precision',
      year,
      geometry: { type: 'Polygon', coordinates: [[[113, 22], [114, 22], [114, 23], [113, 22]]] }
    })], { precision: 'display' })
  }
  downloaded = null
  await component.exportSelected('geojson')
  assert.equal(downloaded, null)
  assert.equal(component.selectedFeature.value, null)
  assert.match(component.message.value, /未返回原始精度几何|已拒绝导出/)
}
{
  const year = 2025
  const { component } = createComponent({ year, featureId: 'fail-shape' })
  requestHandler = async (pathname, params) => {
    assert.equal(pathname, '/api/native-features')
    return nativeResponse(params, [feature({
      featureId: 'fail-shape',
      year,
      geometry: { type: 'Point', coordinates: [113, 22] }
    })])
  }
  downloaded = null
  await component.exportSelected('geojson')
  assert.equal(downloaded, null)
  assert.equal(component.selectedFeature.value, null)
  assert.match(component.message.value, /校验未通过|几何类型/)
}
{
  const year = 2026
  const { component } = createComponent({ year, featureId: 'fail-http' })
  requestHandler = async (pathname) => {
    assert.equal(pathname, '/api/native-features')
    return response({ error: 'geometry unavailable' }, 503)
  }
  downloaded = null
  await component.exportSelected('geojson')
  assert.equal(downloaded, null)
  assert.equal(component.selectedFeature.value, null)
  assert.match(component.message.value, /geometry unavailable/)
}

// Compare-style usage: province=all with no :feature prop falls back to the
// display API only to locate the selected feature's province, then downloads
// the original geometry from that province.
{
  const year = 2023
  const featureId = 'compare-chosen'
  const geometry = { type: 'Polygon', coordinates: [[[113, 22], [114, 22], [114, 23], [113, 23], [113, 22]]] }
  const { component } = createComponent({ year, level: 'county', province: 'all', featureId, selectedOnly: true })
  requestHandler = async (pathname, params) => {
    if (pathname === '/api/features') {
      assert.equal(params.get('year'), String(year))
      assert.equal(params.get('level'), 'county')
      assert.equal(params.get('province'), 'all')
      return response({ type: 'FeatureCollection', features: [feature({ featureId, year, geometry })] })
    }
    assert.equal(pathname, '/api/native-features')
    assert.equal(params.get('province'), '440000')
    assert.equal(params.get('featureId'), featureId)
    return nativeResponse(params, [feature({ featureId, year, geometry })])
  }
  downloaded = null
  await component.exportSelected('geojson')
  assert.ok(downloaded, 'expected Compare-style selected export')
  assert.deepEqual(JSON.parse(await downloaded.text()).features[0].geometry, geometry)
  assert.ok(requests.some(request => request.pathname === '/api/features'))
  assert.ok(requests.some(request => request.pathname === '/api/native-features' && request.query.featureId === featureId))
}

// Wide and tall polygons: every projected SVG path vertex remains in the viewBox.
for (const ring of [
  [[100, 35], [110, 35], [110, 35.01], [100, 35.01], [100, 35]],
  [[105, 30], [105.01, 30], [105.01, 40], [105, 40], [105, 30]]
]) {
  const svg = await (await imageBlob(feature({ geometry: { type: 'Polygon', coordinates: [ring] } }), 'svg')).text()
  const [x, y, w, h] = svg.match(/viewBox="([^"]+)"/)[1].split(' ').map(Number)
  const path = svg.match(/<path d="([^"]+)"/)[1]
  const points = [...path.matchAll(/[ML](-?[\d.]+) (-?[\d.]+)/g)]
  assert.equal(points.length, 4)
  for (const [, sx, sy] of points) {
    assert.ok(+sx >= x && +sx <= x + w && +sy >= y && +sy <= y + h, 'projected vertex outside viewBox')
  }
  assert.ok(w / h >= 0.249 && w / h <= 4.001)
}
console.log('PASS original-precision selected export, 8-field whitelist, failure refusal, Compare compatibility, empty geometries, and wide/tall SVG bounds')
