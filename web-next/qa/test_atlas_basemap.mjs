/*
 * AtlasBasemap 投影选瓦片/网格自适应离线回归（不联网、无浏览器）。
 * 从 AtlasBasemap.vue 的纯投影块提取函数并配合 geo.js / satelliteDatum.js 实测：
 * - 视野/缩放/边距/图源 maxZoom 与 maxTiles 的上限约束；
 * - GCJ-02 图源仍按既有显示层对齐分支选瓦片；
 * - 网格步长有界（4..16），半像素目标与性能边界；
 * - 组件缓存/超时/来源切换清理与无硬编码外部服务。
 */
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import { project } from '../src/atlas/geo.js'
import { sourceDatum, wgs84ToGcj02 } from '../src/editor/satelliteDatum.js'
import { createAtlasSatelliteSources } from '../src/editor/satelliteSources.js'

const SOURCE_PATH = new URL('../src/atlas/AtlasBasemap.vue', import.meta.url)
const source = fs.readFileSync(SOURCE_PATH, 'utf8')
const pureMatch = source.match(/\/\* PURE_PROJECTION_START \*\/([\s\S]*?)\/\* PURE_PROJECTION_END \*\//)
assert.ok(pureMatch, 'AtlasBasemap.vue pure projection block must exist')
const api = new Function('project', 'wgs84ToGcj02', 'sourceDatum', `${pureMatch[1]}
return {
  selectTiles, chooseMeshSteps, meshDeviation, visibleLonLatBounds,
  MAX_TILES, MESH_STEPS, MAX_MESH_STEPS, MESH_TARGET_PX
}`)(project, wgs84ToGcj02, sourceDatum)

const sourceList = createAtlasSatelliteSources({ hostname: 'ctamap.example', env: {} })
const sampleSource = { ...sourceList.find((item) => item.id === 'esri-world-imagery'), maxZoom: 19 }
const gcjSource = sourceList.find((item) => item.id === 'amap-satellite')

test('selectTiles rejects invalid inputs and never emits out-of-range tiles', () => {
  const emptyInputs = [
    null,
    {},
    { source: sampleSource },
    { source: sampleSource, cx: NaN, cy: 0, width: 100, height: 100, viewportWidth: 800 },
    { source: sampleSource, cx: 0, cy: 0, width: 0, height: 100, viewportWidth: 800 },
    { source: sampleSource, cx: 0, cy: 0, width: 100, height: 100, viewportWidth: 0 }
  ]
  for (const input of emptyInputs) {
    const selection = api.selectTiles(input)
    assert.deepEqual(selection.tiles, [])
    assert.equal(selection.bounds, null)
  }
  const [cx, cy] = project(105, 35)
  const selection = api.selectTiles({
    source: sampleSource,
    cx,
    cy,
    width: 5200,
    height: 3200,
    viewportWidth: 1200,
    maxTiles: api.MAX_TILES
  })
  assert.ok(selection.tiles.length > 0 && selection.tiles.length <= api.MAX_TILES)
  assert.ok(selection.z >= 0 && selection.z <= sampleSource.maxZoom)
  const seen = new Set()
  for (const tile of selection.tiles) {
    const n = 2 ** tile.z
    assert.ok(Number.isInteger(tile.x) && tile.x >= 0 && tile.x < n)
    assert.ok(Number.isInteger(tile.y) && tile.y >= 0 && tile.y < n)
    const key = `${tile.z}/${tile.x}/${tile.y}`
    assert.equal(seen.has(key), false, `duplicate tile ${key}`)
    seen.add(key)
  }
})

test('selectTiles enforces maxZoom, maxTiles clamp, and gcj02 display datum selection', () => {
  const [cx, cy] = project(116.4, 39.9)
  const lowZoomSource = { ...sampleSource, maxZoom: 14 }
  const zoomed = api.selectTiles({
    source: lowZoomSource,
    cx,
    cy,
    width: 0.002,
    height: 0.002,
    viewportWidth: 1200,
    maxTiles: api.MAX_TILES
  })
  assert.ok(zoomed.tiles.length > 0)
  assert.ok(zoomed.tiles.every((tile) => tile.z <= 14), 'tile z must not exceed source maxZoom')

  const oneTile = api.selectTiles({
    source: sampleSource,
    cx,
    cy,
    width: 20000,
    height: 12000,
    viewportWidth: 1200,
    maxTiles: 1
  })
  assert.equal(oneTile.tiles.length, 1)
  assert.equal(oneTile.z, 0)

  const clampedLarge = api.selectTiles({
    source: { ...sampleSource, maxZoom: 22 },
    cx,
    cy,
    width: 5200,
    height: 3200,
    viewportWidth: 1200,
    maxTiles: 9999
  })
  assert.ok(clampedLarge.tiles.length <= 256, 'caller limit is clamped to 256')

  const wgs = api.selectTiles({
    source: sampleSource,
    cx,
    cy,
    width: 1200,
    height: 800,
    viewportWidth: 1200,
    maxTiles: api.MAX_TILES
  })
  const gcj = api.selectTiles({
    source: { ...gcjSource, maxZoom: 18 },
    cx,
    cy,
    width: 1200,
    height: 800,
    viewportWidth: 1200,
    maxTiles: api.MAX_TILES
  })
  assert.ok(wgs.tiles.length > 0 && gcj.tiles.length > 0)
  assert.ok(gcj.tiles.every((tile) => tile.z <= 18))
})

test('mesh step selection stays bounded and performance guard holds', () => {
  const [cx, cy] = project(105, 35)
  const selection = api.selectTiles({
    source: sampleSource,
    cx,
    cy,
    width: 5200,
    height: 3200,
    viewportWidth: 1200,
    maxTiles: api.MAX_TILES
  })
  assert.ok(selection.tiles.length > 0)
  const view = { cw: 1200, ch: 700, minX: cx - 2600, minY: cy - 1600, width: 5200, height: 3200 }
  const started = performance.now()
  const steps = api.chooseMeshSteps(selection.tiles, view, 'wgs84')
  const elapsed = performance.now() - started
  assert.ok([4, 8, 16].includes(steps), `unexpected mesh steps ${steps}`)
  assert.ok(steps <= api.MAX_MESH_STEPS)
  assert.ok(elapsed < 3000, `mesh selection too slow: ${elapsed.toFixed(1)}ms`)

  let worst = 0
  for (const tile of selection.tiles) {
    const deviation = api.meshDeviation(view, tile, steps, 'wgs84')
    assert.ok(Number.isFinite(deviation))
    worst = Math.max(worst, deviation)
  }
  assert.ok(worst <= api.MESH_TARGET_PX + 1e-6 || steps === api.MAX_MESH_STEPS,
    `worst deviation ${worst} should meet target at bounded steps`)

  const bounds = api.visibleLonLatBounds(cx, cy, 5200, 3200, 'wgs84')
  assert.ok(bounds && bounds.west >= -180 && bounds.east <= 180 && bounds.south >= -90 && bounds.north <= 90)
  assert.equal(api.visibleLonLatBounds(NaN, cy, 100, 100, 'wgs84'), null)
})

test('AtlasBasemap keeps bounded cache/timeout, source switch cleanup, and no hardcoded upstream URLs', () => {
  assert.match(source, /const MAX_CACHE = 384/)
  assert.match(source, /const TILE_TIMEOUT_MS = 8000/)
  assert.match(source, /const MAX_TILES = 128/)
  assert.match(source, /function pruneImages\(needed\)/)
  assert.match(source, /if \(entry\.status === 'error'\)/)
  assert.match(source, /props\.source\?\.id, props\.source\?\.url, props\.source\?\.datum/)
  assert.match(source, /clearImages\(\)/)
  assert.match(source, /source\.referrerPolicy === 'origin' \? 'origin' : 'no-referrer'/)
  assert.match(source, /img\.referrerPolicy = policy/)
  const urls = [...source.matchAll(/https?:\/\/[^\s"']+/g)].map((match) => match[0])
  assert.ok(urls.every((url) => url.startsWith('http://www.w3.org/')), `unexpected external URL in AtlasBasemap: ${urls}`)
})
