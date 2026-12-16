<script setup>
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { project } from '../atlas/geo.js'

const props = defineProps({ event: { type: Object, default: null } })
const sides = ['before', 'after']
const labels = { before: '旧', after: '新' }
const results = ref({ before: { status: 'idle' }, after: { status: 'idle' } })
const visible = ref({ before: true, after: true })
const zoom = ref(1)
const offset = ref({ x: 0, y: 0 })
const map = ref(null)
let generation = 0
let drag = null

function itemFor(side) { return props.event?.[side] ?? null }
function validItem(item) {
  return item && /^\d{4}$/.test(String(item.year ?? '')) &&
    ['province', 'prefecture', 'county'].includes(item.level) &&
    /^\d{6}$/.test(String(item.provinceCode ?? '')) &&
    String(item.featureId ?? '').trim() !== ''
}
function atlasLink(item) {
  if (!validItem(item)) return null
  return `/atlas/?${new URLSearchParams({ year: String(item.year), province: String(item.provinceCode), level: item.level, featureId: String(item.featureId) })}`
}

// Keep every ring and polygon, without simplification or coordinate rounding.
function makeShape(geometry) {
  const polygons = []
  function collect(g) {
    if (!g || typeof g !== 'object') return false
    if (g.type === 'Polygon' && Array.isArray(g.coordinates)) polygons.push(g.coordinates)
    else if (g.type === 'MultiPolygon' && Array.isArray(g.coordinates)) polygons.push(...g.coordinates)
    else if (g.type === 'GeometryCollection' && Array.isArray(g.geometries) && g.geometries.length) {
      return g.geometries.every(collect)
    } else return false
    return true
  }
  if (!collect(geometry) || !polygons.length) return null
  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity
  const paths = []
  for (const polygon of polygons) {
    if (!Array.isArray(polygon) || !polygon.length) return null
    for (const ring of polygon) {
      if (!Array.isArray(ring) || ring.length < 4) return null
      const points = []
      for (const position of ring) {
        if (!Array.isArray(position) || typeof position[0] !== 'number' || typeof position[1] !== 'number' || !Number.isFinite(position[0]) || !Number.isFinite(position[1]) || Math.abs(position[0]) > 180 || Math.abs(position[1]) > 90) return null
        const [x, y] = project(position[0], position[1])
        if (!Number.isFinite(x) || !Number.isFinite(y)) return null
        minX = Math.min(minX, x); minY = Math.min(minY, y)
        maxX = Math.max(maxX, x); maxY = Math.max(maxY, y)
        points.push(`${x},${y}`)
      }
      if (ring[0][0] !== ring[ring.length - 1][0] || ring[0][1] !== ring[ring.length - 1][1]) return null
      paths.push(`M${points.join('L')}Z`)
    }
  }
  if (!(maxX > minX) || !(maxY > minY)) return null
  return { path: paths.join(''), bounds: [minX, minY, maxX, maxY] }
}

async function loadSide(item, signal) {
  if (!item) return { status: 'missing', message: '该侧暂无可定位的边界。' }
  if (!validItem(item)) return { status: 'invalid', message: '搜索结果缺少有效的年份、省份、层级或要素 ID，无法定位。' }
  const params = new URLSearchParams({ year: String(item.year), level: item.level, province: item.level === 'province' ? 'all' : String(item.provinceCode) })
  try {
    const response = await fetch(`/api/features?${params}`, { signal, headers: { Accept: 'application/geo+json, application/json' } })
    if (!response.ok) throw new Error(`数据请求失败（HTTP ${response.status}）。`)
    const data = await response.json()
    if (data?.type !== 'FeatureCollection' || !Array.isArray(data.features)) throw new Error('要素数据格式不正确。')
    const matches = data.features.filter(feature => {
      const p = feature?.properties
      return feature?.type === 'Feature' && p && String(p.featureId ?? '') === String(item.featureId) &&
        String(p.provinceCode ?? '') === String(item.provinceCode) &&
        (p.year == null || String(p.year) === String(item.year)) && (p.level == null || p.level === item.level)
    })
    if (!matches.length) return { status: 'missing', message: '未找到与该搜索结果匹配的要素。' }
    if (matches.length !== 1) return { status: 'invalid', message: '匹配到多个同 ID 要素，无法确定边界。' }
    const shape = makeShape(matches[0].geometry)
    if (!shape) return { status: 'invalid', message: '匹配要素没有可绘制的有效多边形。' }
    return { status: 'ready', shape }
  } catch (error) {
    if (signal.aborted) throw error
    return { status: 'error', message: error instanceof Error ? error.message : '数据请求失败，请稍后重试。' }
  }
}

watch(() => sides.map(side => {
  const item = itemFor(side)
  return item ? [item.year, item.provinceCode, item.level, item.featureId] : null
}), async (_, __, onCleanup) => {
  const id = ++generation
  const controller = new AbortController()
  onCleanup(() => controller.abort())
  results.value = Object.fromEntries(sides.map(side => [side, { status: itemFor(side) ? 'loading' : 'missing', message: '该侧暂无可定位的边界。' }]))
  zoom.value = 1
  offset.value = { x: 0, y: 0 }
  await Promise.all(sides.map(async side => {
    try {
      const result = await loadSide(itemFor(side), controller.signal)
      if (id === generation && !controller.signal.aborted) results.value = { ...results.value, [side]: result }
    } catch (error) {
      if (!controller.signal.aborted && id === generation) results.value = { ...results.value, [side]: { status: 'error', message: '数据请求失败，请稍后重试。' } }
    }
  }))
}, { immediate: true, deep: true })
onBeforeUnmount(() => { generation++ })

const bounds = computed(() => {
  const all = sides.map(side => results.value[side]?.shape?.bounds).filter(Boolean)
  if (!all.length) return null
  return [Math.min(...all.map(b => b[0])), Math.min(...all.map(b => b[1])), Math.max(...all.map(b => b[2])), Math.max(...all.map(b => b[3]))]
})
// A fixed aspect ratio keeps the shared geographic extent stable across layer switches.
const baseView = computed(() => {
  if (!bounds.value) return [0, 0, 100, 64]
  const [x1, y1, x2, y2] = bounds.value
  const w = Math.max(x2 - x1, (y2 - y1) * 1.5625) * 1.2
  const h = w / 1.5625
  return [(x1 + x2 - w) / 2, (y1 + y2 - h) / 2, w, h]
})
const viewBox = computed(() => {
  const [x, y, w, h] = baseView.value
  const zw = w / zoom.value, zh = h / zoom.value
  return `${x + (w - zw) / 2 + offset.value.x} ${y + (h - zh) / 2 + offset.value.y} ${zw} ${zh}`
})
function changeZoom(factor) { zoom.value = Math.max(1, Math.min(16, zoom.value * factor)); if (zoom.value === 1) offset.value = { x: 0, y: 0 } }
function resetView() { zoom.value = 1; offset.value = { x: 0, y: 0 } }
function startDrag(event) {
  if (event.button !== 0 || !bounds.value) return
  drag = { id: event.pointerId, x: event.clientX, y: event.clientY, offset: { ...offset.value } }
  event.currentTarget.setPointerCapture(event.pointerId)
}
function moveDrag(event) {
  if (!drag || drag.id !== event.pointerId || !map.value) return
  const rect = map.value.getBoundingClientRect()
  if (!rect.width || !rect.height) return
  const w = baseView.value[2] / zoom.value
  const h = baseView.value[3] / zoom.value
  offset.value = { x: drag.offset.x - (event.clientX - drag.x) * w / rect.width, y: drag.offset.y - (event.clientY - drag.y) * h / rect.height }
}
function endDrag(event) { if (drag?.id === event.pointerId) drag = null }
</script>

<template>
  <section class="change-map" aria-label="区划变化地图">
    <header class="heading">
      <div><span class="eyebrow">BOUNDARY COMPARISON</span><h3>区划边界对照</h3><p>同一视野，观察两期边界</p></div>
      <span class="heading-mark" aria-hidden="true">↗</span>
    </header>
    <div class="layers" aria-label="地图图层">
      <div v-for="side in sides" :key="side" class="layer" :class="side">
        <button type="button" class="layer-toggle" :disabled="!results[side].shape" :aria-pressed="!!results[side].shape && visible[side]" :aria-label="`${visible[side] ? '隐藏' : '显示'}${labels[side]}边界`" @click="visible[side] = !visible[side]">
          <span class="swatch" aria-hidden="true"></span><span>{{ labels[side] }}边界</span><span v-if="results[side].shape" class="toggle-state">{{ visible[side] ? '显示' : '隐藏' }}</span>
        </button>
        <div class="layer-details"><strong>{{ itemFor(side)?.name || props.event?.[side + 'Name'] || '暂无对应区划' }}</strong><span v-if="itemFor(side)?.year">{{ itemFor(side).year }} 年<template v-if="itemFor(side)?.code"> · {{ itemFor(side).code }}</template></span></div>
        <a v-if="atlasLink(itemFor(side))" :href="atlasLink(itemFor(side))" class="atlas-link" :aria-label="`在地图集查看${labels[side]}边界`">查看地图集 ↗</a>
        <p v-if="results[side].status === 'loading'" class="layer-status" role="status">正在读取要素…</p>
        <p v-else-if="results[side].status !== 'ready'" class="layer-status" role="status">{{ results[side].message }}</p>
      </div>
    </div>
    <div class="map-frame">
      <svg :style="!bounds ? { visibility: 'hidden' } : null" ref="map" class="map" :viewBox="viewBox" preserveAspectRatio="none" role="img" aria-label="旧边界为橙色虚线，新边界为青色实线，支持拖动平移" @pointerdown="startDrag" @pointermove="moveDrag" @pointerup="endDrag" @pointercancel="endDrag" @lostpointercapture="endDrag" @wheel.prevent="changeZoom($event.deltaY < 0 ? 1.2 : 1 / 1.2)">
        <path v-if="visible.before && results.before.shape" :d="results.before.shape.path" class="shape before-shape" fill-rule="evenodd" vector-effect="non-scaling-stroke" />
        <path v-if="visible.after && results.after.shape" :d="results.after.shape.path" class="shape after-shape" fill-rule="evenodd" vector-effect="non-scaling-stroke" />
      </svg>
      <div v-if="!bounds" class="map-empty" role="status">{{ sides.some(side => results[side].status === 'loading') ? '正在加载边界…' : '暂无可显示的边界' }}</div>
      <div class="map-controls" aria-label="地图缩放控制">
        <button type="button" aria-label="放大地图" :disabled="!bounds || zoom >= 16" @click="changeZoom(1.5)">+</button>
        <button type="button" aria-label="缩小地图" :disabled="!bounds || zoom <= 1" @click="changeZoom(1 / 1.5)">−</button>
        <button type="button" class="reset" aria-label="恢复共同视野" :disabled="!bounds" @click="resetView">复位</button>
      </div>
      <span v-if="bounds" class="map-hint">拖动平移 · 滚轮或按钮缩放</span>
    </div>
    <p class="note">边界来自所选年份的原始要素；颜色叠加仅用于视觉对照。</p>
  </section>
</template>

<style scoped>
.change-map{--ink:#173740;--muted:#6c8181;--line:#dce6df;color:var(--ink);background:#fbfcf8;border:1px solid #dbe7df;border-radius:20px;overflow:hidden;box-shadow:0 12px 36px rgba(24,61,57,.07);font-family:inherit}.heading{display:flex;justify-content:space-between;align-items:center;padding:24px 26px 20px}.eyebrow{font-size:10px;font-weight:800;letter-spacing:.18em;color:#16877c}.heading h3{margin:7px 0 4px;font-size:21px;line-height:1.3}.heading p{margin:0;color:var(--muted);font-size:13px}.heading-mark{display:grid;place-items:center;width:40px;height:40px;border-radius:50%;background:#e6f1ea;color:#14887c;font-size:20px}.layers{display:grid;grid-template-columns:1fr 1fr;gap:10px;padding:0 26px 18px}.layer{min-width:0;padding:14px;border:1px solid var(--line);border-radius:13px;background:#fff}.layer-toggle{display:flex;align-items:center;gap:7px;width:100%;padding:0;border:0;background:transparent;color:var(--ink);font:inherit;font-size:12px;font-weight:700;text-align:left;cursor:pointer}.swatch{width:11px;height:11px;flex:none;border-radius:50%;background:#cf8056}.after .swatch{background:#16877c}.layer-toggle[aria-pressed=false] .swatch{background:#c6d1cd}.toggle-state{margin-left:auto;color:var(--muted);font-size:11px;font-weight:500}.layer-details{display:flex;flex-direction:column;gap:3px;margin-top:12px}.layer-details strong{overflow-wrap:anywhere;font-size:15px}.layer-details span,.layer-status{color:var(--muted);font-size:12px}.layer-status{margin:8px 0 0;line-height:1.5}.atlas-link{display:inline-block;margin-top:10px;color:#087e74;font-size:12px;font-weight:700;text-decoration:none}.atlas-link:hover{text-decoration:underline}.map-frame{position:relative;margin:0 26px;overflow:hidden;border:1px solid #dbe9e2;border-radius:14px;background-color:#eef5ef;background-image:linear-gradient(rgba(47,112,98,.06) 1px,transparent 1px),linear-gradient(90deg,rgba(47,112,98,.06) 1px,transparent 1px);background-size:32px 32px}.map{display:block;width:100%;aspect-ratio:1.5625;touch-action:none;cursor:grab}.map:active{cursor:grabbing}.shape{stroke-linejoin:round;stroke-linecap:round}.before-shape{fill:rgba(213,126,75,.3);stroke:#b85e31;stroke-width:2.5;stroke-dasharray:7 4}.after-shape{fill:rgba(15,145,130,.3);stroke:#087e74;stroke-width:2}.map-empty{position:absolute;inset:0;display:grid;place-items:center;color:#718982;font-size:13px;pointer-events:none}.map-controls{position:absolute;right:12px;top:12px;display:flex;flex-direction:column;gap:4px}.map-controls button{width:36px;height:36px;border:1px solid #d6e5dc;border-radius:8px;background:rgba(255,255,255,.95);color:#244b48;font:inherit;font-size:21px;cursor:pointer;box-shadow:0 2px 8px rgba(20,60,50,.07)}.map-controls button.reset{font-size:11px}.map-controls button:disabled{opacity:.45;cursor:default}.map-hint{position:absolute;left:12px;bottom:10px;padding:5px 8px;border-radius:6px;background:rgba(255,255,255,.85);color:#648078;font-size:11px;pointer-events:none}.note{margin:13px 26px 22px;color:#788c85;font-size:11px;line-height:1.6}button:focus-visible,a:focus-visible{outline:2px solid #087e74;outline-offset:3px}@media(max-width:520px){.heading{padding:20px 16px 16px}.layers{padding:0 16px 14px;gap:8px}.layer{padding:11px}.layer-details strong{font-size:14px}.map-frame{margin:0 16px}.map{aspect-ratio:1.5625}.note{margin:12px 16px 18px}.map-hint{font-size:10px}}
</style>
