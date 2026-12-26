#!/usr/bin/env node
// 编辑页卫星图源与显示层基准单元测试（不联网、不需要凭据）：
//   node qa/test_satellite_sources.mjs
// 覆盖：Esri/Google/高德直接 XYZ 源与归属、Esri 默认、Atlas 既有行为与六源菜单/模板、
//      GCJ-02 仅在瓦片显示采样层对齐 WGS84（Google/Esri 不偏移）及坐标反解精度。
import assert from 'node:assert/strict'
import { createSatelliteSources, createAtlasSatelliteSources, createEditorSatelliteSources, bingQuadkey } from '../src/editor/satelliteSources.js'
import { wgs84ToGcj02, yFromLat } from '../src/editor/satelliteDatum.js'

const MAX_LAT = 85.0511287798066
const clampNum = (value, min, max) => Math.max(min, Math.min(max, value))
const latFromTileY = t => Math.atan(Math.sinh(Math.PI * (1 - 2 * clampNum(t, 0, 1)))) * 180 / Math.PI
const xyzTileSample = (lon, lat, z, sourceWidth = 256, sourceHeight = 256) => {
  const n = 2 ** z
  const clampedLon = clampNum(lon, -180, 180)
  const clampedLat = clampNum(lat, -MAX_LAT, MAX_LAT)
  const tileX = clampNum(Math.floor((clampedLon + 180) / 360 * n), 0, n - 1)
  const tileY = clampNum(Math.floor(yFromLat(clampedLat) * n), 0, n - 1)
  return {
    z, n, tileX, tileY,
    u: (((clampedLon + 180) / 360 * n) - tileX) * sourceWidth,
    v: (yFromLat(clampedLat) * n - tileY) * sourceHeight
  }
}
const gcj02ToWgs84 = (lon, lat) => {
  if (lon < 72.004 || lon > 137.8347 || lat < 0.8293 || lat > 55.8271) return [lon, lat]
  let wLon = lon, wLat = lat
  for (let i = 0; i < 8; i++) {
    const [gLon, gLat] = wgs84ToGcj02(wLon, wLat)
    wLon += lon - gLon
    wLat += lat - gLat
    if (Math.abs(lon - gLon) < 1e-12 && Math.abs(lat - gLat) < 1e-12) break
  }
  return [wLon, wLat]
}
const tileSampleForSource = (source, lon, lat, z) => {
  if (source?.datum === 'gcj02') {
    const [gcjLon, gcjLat] = wgs84ToGcj02(lon, lat)
    return { ...xyzTileSample(gcjLon, gcjLat, z), datum: 'gcj02', gcjLon, gcjLat }
  }
  return { ...xyzTileSample(lon, lat, z), datum: 'wgs84' }
}

let count = 0
function check(condition, message) {
  assert.ok(condition, message)
  count += 1
  console.log(`  ok  ${message}`)
}
const ids = sources => sources.map(source => source.id)
const distanceMeters = ([lon1, lat1], [lon2, lat2]) => {
  const rad = Math.PI / 180
  const dLat = (lat2 - lat1) * rad
  const dLon = (lon2 - lon1) * rad
  const a = Math.sin(dLat / 2) ** 2 + Math.cos(lat1 * rad) * Math.cos(lat2 * rad) * Math.sin(dLon / 2) ** 2
  return 2 * 6371008.8 * Math.asin(Math.sqrt(a))
}

console.log('[Atlas] 保持既有行为')
{
  const prod = createSatelliteSources({ hostname: 'ctamap.example', env: {} })
  check(ids(prod).join(',') === 'osm-standard,osm-de,nasa-modis-terra,nasa-modis-aqua', 'Atlas 生产默认以 osm-standard 起首且不含 Esri')
  const local = createSatelliteSources({ hostname: '127.0.0.1', env: {} })
  check(ids(local)[0] === 'eox-s2cloudless-2024', 'Atlas 本机回环默认仍为 EOX 2024')
  const withEsri = createSatelliteSources({ hostname: 'ctamap.example', env: { VITE_ENABLE_ESRI_BASEMAPS: 'true' } })
  check(ids(withEsri).includes('esri-world-imagery'), 'Atlas 仅显式 VITE_ENABLE_ESRI_BASEMAPS 时保留 Esri')
  check(!ids(prod).includes('google-satellite') && !ids(prod).includes('amap-satellite'), 'Atlas 未被编辑页三家卫星源切换')
}

console.log('[Editor] 三家直接 XYZ 卫星源与归属')
{
  const prod = createEditorSatelliteSources({ hostname: 'ctamap.example', env: {} })
  const esri = prod[0]
  const google = prod.find(source => source.id === 'google-satellite')
  const amap = prod.find(source => source.id === 'amap-satellite')
  check(esri.id === 'esri-world-imagery', '编辑页图源第一项/默认选择为 esri-world-imagery')
  check(ids(prod).slice(0, 3).join(',') === 'esri-world-imagery,google-satellite,amap-satellite', '编辑页前三项为 Esri/Google/高德')
  check(esri.available === true && typeof esri.url === 'function', 'Esri 直接可用，不受其他图源影响')
  check(esri.label.includes('World Imagery'), 'Esri 标签保留 World Imagery')
  check(esri.attribution === 'Source: Esri, Vantor, Earthstar Geographics, and the GIS User Community', 'Esri 完整归属标记与既有项目一致')
  check(esri.url(5, 10, 20) === 'https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/5/20/10', 'Esri 复用既有 World Imagery /tile/{z}/{y}/{x} 服务路径')
  check(esri.datum === 'wgs84', 'Esri World Imagery 按 WGS84 显示')
  check(Boolean(google) && google.available === true && typeof google.url === 'function', 'Google 直接 XYZ 图源可用')
  check(google.url(3, 4, 5) === 'https://mt1.google.com/vt/lyrs=s&x=4&y=5&z=3', 'Google 卫星采用标准 XYZ 模板且 x/y/z 映射正确')
  check(google.attribution.includes('Imagery © Google'), 'Google 展示提供方明确署名')
  check(google.datum === 'wgs84', 'Google 卫星按实测同瓦片对齐标为 WGS84，不套 GCJ-02')
  check(Boolean(amap) && amap.available === true && typeof amap.url === 'function', '高德直接 XYZ 卫星图源可用')
  check(amap.url(3, 4, 5) === 'https://webst01.is.autonavi.com/appmaptile?style=6&x=4&y=5&z=3', '高德卫星采用 style=6 标准 XYZ 模板且 x/y/z 映射正确')
  check(amap.attribution.includes('高德地图'), '高德展示提供方明确署名')
  check(amap.datum === 'gcj02', '高德卫星按实测偏移标为 GCJ-02，仅在显示层对齐')
  check(prod.every(source => source.available !== false && typeof source.url === 'function'), '编辑页图源列表无需 Key/域配置即可选择')
  const local = createEditorSatelliteSources({ hostname: '127.0.0.1', env: {} })
  check(local[0].id === 'esri-world-imagery' && ids(local).includes('eox-s2cloudless-2024'), '本机构建保留 EOX 但默认仍为 Esri')
}

console.log('[Display] GCJ-02 仅在瓦片显示采样层对齐 WGS84')
{
  const beijing = [116.397428, 39.90923]
  const shifted = wgs84ToGcj02(...beijing)
  const delta = distanceMeters(beijing, shifted)
  check(delta > 100 && delta < 900, `北京 WGS84->GCJ02 偏移量符合量级（${delta.toFixed(1)} m）`)
  const back = gcj02ToWgs84(...shifted)
  check(Math.hypot(back[0] - beijing[0], back[1] - beijing[1]) < 1e-8, 'GCJ02->WGS84 迭代反解可恢复原坐标')
  const paris = [2.3522, 48.8566]
  check(wgs84ToGcj02(...paris)[0] === paris[0] && wgs84ToGcj02(...paris)[1] === paris[1], '中国范围外 GCJ 图源不产生偏移')
  const sources = createEditorSatelliteSources({ hostname: 'ctamap.example', env: {} })
  const esri = sources.find(source => source.id === 'esri-world-imagery')
  const google = sources.find(source => source.id === 'google-satellite')
  const amap = sources.find(source => source.id === 'amap-satellite')
  const plainSample = xyzTileSample(beijing[0], beijing[1], 18)
  for (const [name, source] of [['Esri', esri], ['Google', google]]) {
    const sample = tileSampleForSource(source, beijing[0], beijing[1], 18)
    check(sample.datum === 'wgs84' && sample.tileX === plainSample.tileX && sample.tileY === plainSample.tileY &&
      Math.abs(sample.u - plainSample.u) < 1e-9 && Math.abs(sample.v - plainSample.v) < 1e-9,
      `${name}/WGS84 图源按标准 Web Mercator 采样，未套 GCJ 偏移`)
  }
  const gcjSample = tileSampleForSource(amap, beijing[0], beijing[1], 18)
  check(gcjSample.datum === 'gcj02', '高德 datum:gcj02 图源走显示层对齐分支')
  const gcjFromSample = [gcjSample.tileX + gcjSample.u / 256, gcjSample.tileY + gcjSample.v / 256]
  const sampleLon = gcjFromSample[0] / gcjSample.n * 360 - 180
  const sampleLat = latFromTileY(gcjFromSample[1] / gcjSample.n)
  check(Math.abs(sampleLon - gcjSample.gcjLon) < 1e-9 && Math.abs(sampleLat - gcjSample.gcjLat) < 1e-9,
    'GCJ 采样到达的瓦片内像素经纬度与 GCJ-02 坐标严格一致（无二次错位）')
  const recovered = gcj02ToWgs84(sampleLon, sampleLat)
  check(Math.hypot(recovered[0] - beijing[0], recovered[1] - beijing[1]) < 1e-6,
    '按显示层采样反向还原落在 WGS84 矢量位置（防错位可验证）')
  const plainShift = distanceMeters(beijing, [sampleLon, sampleLat])
  check(plainShift > 100 && plainShift < 900, `GCJ 采样位移量与实际偏移一致（${plainShift.toFixed(1)} m）`)
  const outsideSample = tileSampleForSource(amap, paris[0], paris[1], 12)
  const outsidePlain = xyzTileSample(paris[0], paris[1], 12)
  check(outsideSample.tileX === outsidePlain.tileX && outsideSample.tileY === outsidePlain.tileY &&
    Math.abs(outsideSample.u - outsidePlain.u) < 1e-9, 'GCJ 图源在中国范围外采样与 WGS84 一致')
  check(Math.abs(yFromLat(0)) === 0.5, 'Web Mercator 赤道 y 归一化正确')
}

console.log('[Atlas /atlas/] 既有默认保留 + 六源指定模板（无密钥/代理）')
{
  const prod = createAtlasSatelliteSources({ hostname: 'ctamap.example', env: {} })
  const local = createAtlasSatelliteSources({ hostname: '127.0.0.1', env: {} })
  const prodIds = ids(prod)
  check(prod[0].id === 'osm-standard' && prod[1].id === 'osm-de', 'Atlas 线上默认优先标准 OSM，德国镜像降为备选')
  check(local[0].id === 'eox-s2cloudless-2024', 'Atlas 本机默认仍沿用既有 EOX 2024')
  check(prodIds.slice(0, 4).join(',') === 'osm-standard,osm-de,nasa-modis-terra,nasa-modis-aqua', '既有 OSM/NASA 源保留且标准 OSM 优先')
  check(local.some(source => source.id === 'eox-s2cloudless-2018'), '本机既有 EOX 2018 保留')
  for (const id of ['google-satellite', 'esri-world-imagery', 'bing-satellite', 'amap-satellite']) {
    check(prodIds.includes(id), `Atlas 菜单含指定源 ${id}`)
    const source = prod.find(item => item.id === id)
    check(source && typeof source.url === 'function' && source.available !== false, `${id} 无需密钥即可点击`)
    check(!/token|mk=|tk=|key=|secret/i.test(source.url(5, 10, 20)), `${id} URL 不含鉴权参数/密钥`)
  }
  check(!prodIds.includes('geovis-satellite') && !prodIds.includes('jilin-satellite'), 'Atlas 默认隐藏未配服务端凭据的星图/吉林源')
  const gatedProd = createAtlasSatelliteSources({
    hostname: 'ctamap.example',
    env: { VITE_ENABLE_GEOVIS_BASEMAP: 'true', VITE_ENABLE_JILIN_BASEMAP: 'true' }
  })
  const gatedIds = ids(gatedProd)
  check(gatedIds.includes('geovis-satellite') && gatedIds.includes('jilin-satellite'), '显式配置门禁后 Atlas 菜单保留星图/吉林手动源')
  const gatedNonTrue = createAtlasSatelliteSources({
    hostname: 'ctamap.example',
    env: { VITE_ENABLE_GEOVIS_BASEMAP: '1', VITE_ENABLE_JILIN_BASEMAP: 'yes' }
  })
  check(!ids(gatedNonTrue).includes('geovis-satellite') && !ids(gatedNonTrue).includes('jilin-satellite'), '非 true 的配置值不会放行星图/吉林源')
  const google = prod.find(source => source.id === 'google-satellite')
  check(google.url(3, 4, 5) === 'https://mt0.google.com/vt/lyrs=s&hl=en&x=4&y=5&z=3', 'Atlas Google 使用 mt0 HTTPS 与 hl=en 模板')
  const esri = prod.find(source => source.id === 'esri-world-imagery')
  check(esri.url(5, 10, 20) === 'https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/5/20/10', 'Atlas Esri 使用 /tile/{z}/{y}/{x}')
  const bing = prod.find(source => source.id === 'bing-satellite')
  check(bingQuadkey(0, 0, 1) === '0' && bingQuadkey(1, 0, 1) === '1' && bingQuadkey(0, 1, 1) === '2' && bingQuadkey(1, 1, 1) === '3', 'Bing quadkey 基础象限正确')
  check(bingQuadkey(3, 5, 3) === '213', 'Bing quadkey z=3 已知编号正确')
  check(bing.url(3, 4, 5) === 'https://ecn.t3.tiles.virtualearth.net/tiles/a302.jpeg?g=1', 'Atlas Bing 使用 quadkey q 模板')
  const amap = prod.find(source => source.id === 'amap-satellite')
  check(amap.url(3, 4, 5) === 'https://webst01.is.autonavi.com/appmaptile?style=6&x=4&y=5&z=3', 'Atlas 高德沿用 style=6 原地址')
  check(amap.datum === 'gcj02', 'Atlas 高德标记 gcj02 仅在显示采样层对齐')
  const geovis = gatedProd.find(source => source.id === 'geovis-satellite')
  const jilin = gatedProd.find(source => source.id === 'jilin-satellite')
  check(geovis.url(6, 7, 8) === '/api/basemap/geovis/6/7/8', 'Atlas 星图走同站 /api/basemap/geovis/{z}/{x}/{y}')
  check(jilin.url(6, 7, 8) === '/api/basemap/jilin/6/7/8', 'Atlas 吉林走同站 /api/basemap/jilin/{z}/{x}/{y}')
  check(geovis.attribution.includes('Geovis') && geovis.label.includes('星图'), '星图手动源保留署名与标签')
  check(jilin.attribution.includes('Jilin') && jilin.label.includes('吉林'), '吉林手动源保留署名与标签')
  const withEox = createAtlasSatelliteSources({ hostname: 'ctamap.example', env: { VITE_ENABLE_EOX: 'true' } })
  check(ids(withEox).includes('eox-s2cloudless-2024'), '在线显式 EOX 门禁仍单独生效')
  const withEsri = createAtlasSatelliteSources({ hostname: 'ctamap.example', env: { VITE_ENABLE_ESRI_BASEMAPS: 'true' } })
  check(ids(withEsri).filter(id => id === 'esri-world-imagery').length === 1, 'Esri 按 id 去重不重复')
  const editor = createEditorSatelliteSources({ hostname: 'ctamap.example', env: {} })
  check(ids(editor).slice(0, 3).join(',') === 'esri-world-imagery,google-satellite,amap-satellite' &&
    editor.find(source => source.id === 'google-satellite').url(3, 4, 5) === 'https://mt1.google.com/vt/lyrs=s&x=4&y=5&z=3',
    '编辑页既有图源/默认模板未被影响')
}

console.log(`ALL PASS (${count} checks)`)
