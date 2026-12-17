<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import RegionExport from '../components/RegionExport.vue'

const params = new URLSearchParams(window.location.search)
const validYear = (value, fallback) => /^\d{4}$/.test(value || '') && +value >= 1949 && +value <= 2026 ? +value : fallback
const year = ref(validYear(params.get('year'), 2018))
const to = ref(validYear(params.get('to'), 2019))
const province = ref(/^\d{6}$/.test(params.get('province') || '') || params.get('province') === 'all' ? params.get('province') : '370000')
const level = ref(['province', 'prefecture', 'county'].includes(params.get('level')) ? params.get('level') : 'prefecture')
const levels = [{ value: 'province', label: '省级' }, { value: 'prefecture', label: '地级' }, { value: 'county', label: '县级' }]
const years = Array.from({ length: 78 }, (_, i) => 2026 - i)
const catalog = ref([null, null])
const data = ref([[], []])
const errors = ref([])
const loading = ref(false)
const split = ref(50)
const selected = ref(null)
const view = ref([117.15, -36.85, 1.35, 1.2])
const mapElement = ref(null)
const mapSize = ref({ width: 0, height: 0 })
let resizeObserver
let controller
let requestNumber = 0
let drag = null
let initial = true

const provinces = computed(() => {
  const items = new Map([['all', { code: 'all', name: '全国' }]])
  for (const c of catalog.value) for (const item of c?.levels?.province || []) {
    const code = String(item.code || '')
    if (/^\d{6}$/.test(code) && !items.has(code)) items.set(code, { code, name: item.name || code })
  }
  if (!/^\d{6}$/.test(province.value) && province.value !== 'all') province.value = 'all'
  if (!items.has(province.value)) items.set(province.value, { code: province.value, name: province.value === '370000' ? '山东省' : province.value })
  return [...items.values()].sort((a, b) => a.code.localeCompare(b.code))
})
const provinceName = computed(() => province.value === 'all' ? '全国' : (provinces.value.find(p => p.code === province.value)?.name || province.value))
const label = computed(() => levels.find(l => l.value === level.value)?.label)

function rings(geometry) {
  if (!geometry) return []
  if (geometry.type === 'Polygon') return geometry.coordinates || []
  if (geometry.type === 'MultiPolygon') return (geometry.coordinates || []).flat()
  return []
}
function pathOf(feature) {
  return rings(feature.geometry).map(ring => ring.filter(p => Number.isFinite(+p[0]) && Number.isFinite(+p[1])).map((p, i) => `${i ? 'L' : 'M'}${+p[0]},${-p[1]}`).join('') + 'Z').join('')
}
function polygonParts(geometry) {
  const polygons = geometry?.type === 'Polygon' ? [geometry.coordinates] : geometry?.type === 'MultiPolygon' ? geometry.coordinates : []
  return (polygons || []).filter(p => p?.[0]?.length >= 3).map(polygon => {
    const outer = polygon[0]
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity
    for (const point of outer) {
      const x = Number(point[0]), y = -Number(point[1])
      if (!Number.isFinite(x) || !Number.isFinite(y)) continue
      minX = Math.min(minX, x); maxX = Math.max(maxX, x); minY = Math.min(minY, y); maxY = Math.max(maxY, y)
    }
    return { polygon, bounds: [minX, minY, maxX, maxY] }
  }).filter(part => Number.isFinite(part.bounds[0]))
}
function insideRing(x, y, ring) {
  let inside = false
  for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
    const xi = +ring[i][0], yi = -ring[i][1], xj = +ring[j][0], yj = -ring[j][1]
    if ((yi > y) !== (yj > y) && x < (xj - xi) * (y - yi) / (yj - yi) + xi) inside = !inside
  }
  return inside
}
function insidePolygon(x, y, polygon) {
  return insideRing(x, y, polygon[0]) && !polygon.slice(1).some(ring => insideRing(x, y, ring))
}
const shapes = computed(() => data.value.map(features => features.map((feature, index) => ({ feature, path: pathOf(feature), parts: polygonParts(feature.geometry), key: `${feature.properties?.featureId ?? feature.properties?.code ?? index}-${index}` })).filter(s => s.path)))
// Search only the visible, unclipped portion of each polygon; never place an anchor in a hole.
const labels = computed(() => {
  const { width, height } = mapSize.value
  const [vx, vy, vw, vh] = view.value
  if (!width || !height) return [[], []]
  const scale = Math.min(width / vw, height / vh)
  const ox = (width - vw * scale) / 2, oy = (height - vh * scale) / 2
  const cut = width * split.value / 100
  return shapes.value.map((side, sideIndex) => {
    const left = sideIndex ? cut + 24 : 8, right = sideIndex ? width - 8 : cut - 24
    const placed = []
    const ordered = [...side].sort((a, b) => {
      const priority = s => /^(莱芜市|济南市)$/.test(s.feature.properties?.name || '') ? 1 : 0
      return priority(b) - priority(a)
    })
    for (const shape of ordered) {
      const name = String(shape.feature.properties?.name || '').trim()
      if (!name) continue
      const textWidth = Math.max(32, [...name].length * 13 + 8)
      if (right - left < textWidth) continue
      let best = null
      for (const part of shape.parts) {
        const [minX, minY, maxX, maxY] = part.bounds
        const x0 = Math.max(ox + (minX - vx) * scale, left + textWidth / 2)
        const x1 = Math.min(ox + (maxX - vx) * scale, right - textWidth / 2)
        const y0 = Math.max(oy + (minY - vy) * scale, 58)
        const y1 = Math.min(oy + (maxY - vy) * scale, height - 38)
        if (x1 <= x0 || y1 <= y0) continue
        // Center-first sampling gives an interior anchor even for concave polygons.
        for (let row = 0; row < 9; row++) for (let col = 0; col < 9; col++) {
          const px = x0 + (col + 0.5) * (x1 - x0) / 9
          const py = y0 + (row + 0.5) * (y1 - y0) / 9
          if (placed.some(p => Math.abs(p.x - px) < (p.width + textWidth) / 2 + 12 && Math.abs(p.y - py) < 25)) continue
          if (!insidePolygon(vx + (px - ox) / scale, vy + (py - oy) / scale, part.polygon)) continue
          const score = Math.min(px - x0, x1 - px, py - y0, y1 - py)
          if (!best || score > best.score) best = { x: px, y: py, width: textWidth, score, name, key: shape.key }
        }
      }
      if (best) placed.push(best)
    }
    return placed
  })
})
const showLaiwuNote = computed(() => province.value === '370000' && level.value === 'prefecture' && year.value === 2018 && to.value === 2019 && !loading.value && data.value[0].some(f => f.properties?.name === '莱芜市') && data.value[0].some(f => f.properties?.name === '济南市') && data.value[1].some(f => f.properties?.name === '济南市') && !data.value[1].some(f => f.properties?.name === '莱芜市'))
function fit() {
  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity
  for (const collection of data.value) for (const f of collection) for (const ring of rings(f.geometry)) for (const p of ring) {
    const x = +p[0], y = -p[1]
    if (!Number.isFinite(x) || !Number.isFinite(y)) continue
    minX = Math.min(minX, x); maxX = Math.max(maxX, x); minY = Math.min(minY, y); maxY = Math.max(maxY, y)
  }
  if (Number.isFinite(minX)) {
    const w = Math.max(maxX - minX, 0.1), h = Math.max(maxY - minY, 0.1)
    view.value = [minX - w * 0.08, minY - h * 0.08, w * 1.16, h * 1.16]
  }
}
function zoom(factor) {
  const [x, y, w, h] = view.value
  const nextW = Math.max(0.01, Math.min(360, w * factor))
  const scale = nextW / w
  view.value = [x + (w - nextW) / 2, y + (h - h * scale) / 2, nextW, h * scale]
}
function startPan(event) {
  if (event.button !== 0 || event.target.closest?.('button, input')) return
  drag = { x: event.clientX, y: event.clientY, view: [...view.value], moved: false }
}
function movePan(event) {
  if (!drag || !mapElement.value) return
  const rect = mapElement.value.getBoundingClientRect()
  const [x, y, w, h] = drag.view
  // SVG uses xMidYMid meet: one map unit has the same screen scale on both axes.
  const scale = Math.min(rect.width / w, rect.height / h)
  const dx = event.clientX - drag.x, dy = event.clientY - drag.y
  if (Math.abs(dx) + Math.abs(dy) > 3 && !drag.moved) {
    drag.moved = true
    event.currentTarget.setPointerCapture(event.pointerId)
  }
  if (drag.moved) view.value = [x - dx / scale, y - dy / scale, w, h]
}
function moveSplit(event) {
  const rect = mapElement.value?.getBoundingClientRect()
  if (rect?.width) split.value = Math.max(0, Math.min(100, Math.round((event.clientX - rect.left) / rect.width * 100)))
}
function startSplit(event) {
  event.currentTarget.setPointerCapture(event.pointerId)
  moveSplit(event)
}
function splitKey(event) {
  if (event.key === 'ArrowLeft' || event.key === 'ArrowDown') split.value = Math.max(0, split.value - 2)
  else if (event.key === 'ArrowRight' || event.key === 'ArrowUp') split.value = Math.min(100, split.value + 2)
  else if (event.key === 'Home') split.value = 0
  else if (event.key === 'End') split.value = 100
  else return
  event.preventDefault()
}
let suppressClick = false
function endPan() { if (drag?.moved) { suppressClick = true; setTimeout(() => { suppressClick = false }, 0) } drag = null }
function selectFeature(feature, side) {
  if (loading.value || suppressClick || drag?.moved) return
  selected.value = { feature, side }
}
const counterpart = computed(() => {
  if (!selected.value) return null
  const code = String(selected.value.feature.properties?.code || '')
  if (!code) return null
  const matches = data.value[1 - selected.value.side].filter(f => String(f.properties?.code || '') === code)
  return matches.length === 1 ? matches[0] : null
})
const selectedProps = computed(() => selected.value?.feature?.properties || {})
const selectedYear = computed(() => selected.value?.side === 1 ? to.value : year.value)
const selectedFeatureId = computed(() => String(selectedProps.value.featureId ?? ''))
const fullYearDownloadUrl = computed(() => `/api/download?${new URLSearchParams({ year: String(selected.value ? selectedYear.value : year.value) })}`)
const changesUrl = computed(() => {
  const name = String(selectedProps.value.name || '').trim()
  return name ? `/changes/?${new URLSearchParams({ q: name })}` : null
})
function targetUrl(path) {
  const p = new URLSearchParams({ year: String(selected.value?.side === 1 ? to.value : year.value), province: province.value, level: level.value })
  if (selectedProps.value.code) p.set('code', String(selectedProps.value.code))
  if (selectedProps.value.featureId) p.set('featureId', String(selectedProps.value.featureId))
  return `${path}/?${p}`
}
async function getJson(url, signal) {
  const response = await fetch(url, { signal, headers: { Accept: 'application/json' } })
  if (!response.ok) throw new Error(`HTTP ${response.status}`)
  return response.json()
}
async function load(resetView) {
  controller?.abort()
  controller = new AbortController()
  const id = ++requestNumber
  loading.value = true; errors.value = []; selected.value = null
  const sides = [year.value, to.value]
  const requests = sides.flatMap(y => [
    getJson(`/api/catalog?${new URLSearchParams({ year: String(y) })}`, controller.signal),
    getJson(`/api/features?${new URLSearchParams({ year: String(y), level: level.value, province: province.value })}`, controller.signal)
  ])
  const result = await Promise.allSettled(requests)
  if (id !== requestNumber) return
  const nextCatalog = [], nextData = [], issues = []
  sides.forEach((y, i) => {
    const c = result[i * 2], f = result[i * 2 + 1]
    if (c.status === 'fulfilled' && c.value?.levels) nextCatalog[i] = c.value
    else { nextCatalog[i] = null; issues.push(`${y} 年目录加载失败`) }
    if (f.status === 'fulfilled' && f.value?.type === 'FeatureCollection' && Array.isArray(f.value.features)) nextData[i] = f.value.features
    else { nextData[i] = []; issues.push(`${y} 年地图加载失败`) }
  })
  catalog.value = nextCatalog; data.value = nextData; errors.value = issues; loading.value = false
  if (resetView) fit()
}
watch([year, to, province, level], ([y, t, p, l], old) => {
  const url = new URL(window.location.href)
  for (const [key, value] of Object.entries({ year: y, to: t, province: p, level: l })) url.searchParams.set(key, String(value))
  window.history.replaceState(window.history.state, '', url)
  const defaultLaiwu = initial && y === 2018 && t === 2019 && p === '370000' && l === 'prefecture'
  const reset = !defaultLaiwu && (initial || p !== old?.[2] || l !== old?.[3])
  initial = false
  load(reset)
}, { immediate: true })
onMounted(() => {
  resizeObserver = new ResizeObserver(entries => {
    const rect = entries[0]?.contentRect
    if (rect) mapSize.value = { width: rect.width, height: rect.height }
  })
  if (mapElement.value) resizeObserver.observe(mapElement.value)
})
onBeforeUnmount(() => { ++requestNumber; controller?.abort(); resizeObserver?.disconnect() })
</script>

<template>
  <div class="compare-page">
    <div class="intro">
      <div><div class="eyebrow">CTAmap / TEMPORAL COMPARISON</div><h1>时序对照<span>。</span></h1><p>同一视野，比较两年行政区划差异。</p></div>
      <div class="intro-note"><span>观察方法</span>拖动分割线比较边界，拖动画布平移，滚轮缩放。</div>
    </div>

    <section class="workspace" aria-label="行政区划对照">
      <div class="controls">
        <div class="control-title"><span class="control-number">01</span><div><strong>设置对照</strong><small>年份与范围</small></div></div>
        <label>左侧年份<select v-model.number="year"><option v-for="y in years" :key="y" :value="y">{{ y }} 年</option></select></label>
        <span class="arrow" aria-hidden="true">→</span>
        <label>右侧年份<select v-model.number="to"><option v-for="y in years" :key="y" :value="y">{{ y }} 年</option></select></label>
        <label>省份<select v-model="province"><option v-for="p in provinces" :key="p.code" :value="p.code">{{ p.code === 'all' ? '全国' : `${p.name} · ${p.code}` }}</option></select></label>
        <label>行政层级<select v-model="level"><option v-for="l in levels" :key="l.value" :value="l.value">{{ l.label }}</option></select></label>
        <button type="button" class="swap-button" title="交换左右年份" @click="[year, to] = [to, year]">⇄ 交换</button>
      </div>
      <div class="map-heading"><div><span class="live-dot"></span><strong>{{ provinceName }}</strong><span class="subheading">{{ label }}边界 · 同视野对照</span></div><span class="hint">拖动平移 · 滚轮缩放</span></div>
      <div ref="mapElement" class="map" @pointerdown="startPan" @pointermove="movePan" @pointerup="endPan" @pointercancel="endPan" @wheel.prevent="zoom($event.deltaY < 0 ? 0.8 : 1.25)">
        <div class="map-grid"></div>
        <template v-for="(side, index) in shapes" :key="index">
          <svg class="map-layer" :class="{ 'right-layer': index === 1 }" :style="index === 0 ? { clipPath: `inset(0 ${100 - split}% 0 0)` } : { clipPath: `inset(0 0 0 ${split}%)` }" :viewBox="view.join(' ')" preserveAspectRatio="xMidYMid meet" :aria-label="`${index ? to : year} 年地图`">
            <path v-for="shape in side" :key="shape.key" :d="shape.path" :class="{ active: selected?.feature === shape.feature }" fill-rule="evenodd" vector-effect="non-scaling-stroke" @click.stop="selectFeature(shape.feature, index)"><title>{{ shape.feature.properties?.name || '未命名' }} {{ shape.feature.properties?.code || '' }}</title></path>
          </svg>
        </template>
        <div v-for="(sideLabels, index) in labels" :key="`labels-${index}`" class="label-layer" :style="index === 0 ? { clipPath: `inset(0 ${100 - split}% 0 0)` } : { clipPath: `inset(0 0 0 ${split}%)` }" aria-hidden="true">
          <span v-for="item in sideLabels" :key="item.key" class="map-label" :style="{ left: `${item.x}px`, top: `${item.y}px` }">{{ item.name }}</span>
        </div>
        <div class="year-tag left-tag"><i></i>{{ year }} <small>左侧</small></div><div class="year-tag right-tag"><i></i>{{ to }} <small>右侧</small></div>
        <div class="divider" :style="{ left: `${split}%` }" aria-hidden="true"><span>‹ ›</span></div>
        <div class="split-input" role="slider" tabindex="0" aria-label="调整左右年份分割位置" aria-valuemin="0" aria-valuemax="100" :aria-valuenow="split" :aria-valuetext="`左侧占 ${split}%`" :style="{ left: `${split}%` }" @pointerdown.stop.prevent="startSplit" @pointermove.stop="event => { if (event.buttons) moveSplit(event) }" @pointerup.stop @keydown="splitKey"></div>
        <div class="map-tools" @pointerdown.stop><button type="button" aria-label="放大地图" @click="zoom(0.7)">+</button><button type="button" aria-label="缩小地图" @click="zoom(1.4)">−</button><button class="fit-button" type="button" @click="fit">全图</button></div>
        <div v-if="loading" class="map-status" role="status">正在加载两年地图…</div>
        <div v-else-if="!shapes[0].length && !shapes[1].length" class="map-status">当前范围没有可显示的地图数据</div>
        <div class="map-caption">{{ province }} <span>/</span> {{ label }} <span>/</span> {{ year }} — {{ to }}</div>
        <div class="guide-tip" aria-hidden="true">拖动手柄切换两年边界</div>
      </div>
      <p v-if="showLaiwuNote" class="case-note"><strong>案例说明</strong>2018 年莱芜市在地级层单列，2019 年并入济南市。</p>
      <div v-if="errors.length" class="error" role="alert">{{ errors.join('；') }}。请检查本地数据服务。<button type="button" @click="load(false)">重试</button></div>
      <div class="map-footer"><span><b></b> 点击区域查看信息</span><span>以年度数据为准</span></div>
    </section>

    <section class="details">
      <div class="detail-heading"><span class="control-number">02</span><div><h2>区域信息</h2><p>点击地图区域查看记录。</p></div></div>
      <div v-if="selected" class="detail-content">
        <div class="selected-name"><span>{{ selected.side === 0 ? year : to }} 年 · {{ label }}</span><strong>{{ selectedProps.name || '未提供名称' }}</strong><code>{{ selectedProps.code || '未提供代码' }}</code></div>
        <div class="comparison"><span>另一年份的同代码记录</span><strong v-if="counterpart">{{ counterpart.properties?.name || '未提供名称' }} <code>{{ counterpart.properties?.code }}</code></strong><strong v-else>未找到唯一的同代码记录</strong><p>仅按代码匹配，不代表沿革或范围一致。</p></div>
        <div class="actions"><a v-if="changesUrl" class="change-link" :href="changesUrl">查看变更 ↗</a><a :href="targetUrl('/atlas')">查看年度地图 ↗</a><a :href="targetUrl('/edit')">提交修订 ↗</a><RegionExport v-if="selectedFeatureId" :selected-only="true" :year="selectedYear" :level="level" :province="province" :feature-id="selectedFeatureId" /><a v-else :href="fullYearDownloadUrl">下载全年数据 ↗</a></div>
      </div>
      <div v-else class="empty-detail"><span>↖</span><p>点击地图上的区域<br><small>查看名称、代码及相关入口</small><br><a :href="fullYearDownloadUrl">下载全年数据 ↗</a></p></div>
      <p class="caution">提示：年份间名称、代码及要素数量可能不同，差异需结合权威资料核实。</p>
    </section>
  </div>
</template>

<style scoped>
.compare-page{max-width:1440px;margin:0 auto;padding:44px 32px 80px;color:#142f40}.intro{display:flex;justify-content:space-between;align-items:end;gap:30px;margin-bottom:30px}.eyebrow{font-size:11px;letter-spacing:.18em;color:#087f78;font-weight:700;margin-bottom:12px}.intro h1{font-size:clamp(32px,4vw,48px);letter-spacing:.02em}.intro h1 span{color:#087f78}.intro p{color:#667c85;margin-top:9px;font-size:15px}.intro-note{max-width:315px;border-left:2px solid #087f78;padding-left:16px;color:#647983;font-size:13px;line-height:1.7}.intro-note span{display:block;color:#142f40;font-weight:700;margin-bottom:3px}.workspace,.details{background:#fff;border:1px solid #e4e8e4;box-shadow:0 12px 35px rgba(20,47,64,.06)}.controls{display:flex;align-items:end;gap:14px;padding:20px 24px;border-bottom:1px solid #e8eeeb;flex-wrap:wrap}.control-title,.detail-heading{display:flex;align-items:center;gap:12px;margin-right:auto}.control-number{display:grid;place-items:center;width:32px;height:32px;border:1px solid #b6d5d0;border-radius:50%;color:#087f78;font-size:11px;font-weight:700;flex:none}.control-title strong,.control-title small{display:block}.control-title strong{font-size:14px}.control-title small{color:#889a9f;font-size:11px}.controls label{display:grid;gap:4px;font-size:11px;font-weight:700;color:#768a91}.controls select{min-width:116px;max-width:220px;border:1px solid #d9e3df;border-radius:var(--radius-control);background:#fafcfb;color:#142f40;padding:9px 28px 9px 10px;font:inherit;font-size:13px;cursor:pointer}.arrow{color:#9fb0b2;padding-bottom:8px}.map-heading{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:15px 24px;font-size:14px}.map-heading>div{display:flex;align-items:center;gap:9px;flex-wrap:wrap}.live-dot,.map-footer b{width:7px;height:7px;background:#087f78;border-radius:50%;display:inline-block}.subheading,.hint{color:#8a9a9e;font-size:12px}.map{height:clamp(390px,56vw,650px);position:relative;overflow:hidden;background:#eaf1ef;touch-action:none;cursor:grab}.map:active{cursor:grabbing}.map-grid{position:absolute;inset:0;background-image:linear-gradient(#d7e6e2 1px,transparent 1px),linear-gradient(90deg,#d7e6e2 1px,transparent 1px);background-size:52px 52px;opacity:.55}.map-layer{position:absolute;inset:0;width:100%;height:100%;max-width:none}.map-layer path{fill:#b1ccc4;stroke:#faf9f5;stroke-width:1.1;cursor:pointer;transition:fill .15s}.map-layer.right-layer path{fill:#83b5a9}.map-layer path:hover,.map-layer path.active{fill:#087f78;stroke:#fff;stroke-width:1.7}.year-tag{position:absolute;top:18px;z-index:2;background:rgba(255,255,255,.92);padding:8px 12px;font-weight:700;font-size:14px;box-shadow:0 2px 10px #142f4012;pointer-events:none}.year-tag i{display:inline-block;width:7px;height:7px;background:#a5c7bd;border-radius:50%;margin-right:7px}.right-tag i{background:#087f78}.year-tag small{font-size:11px;color:#849794;font-weight:400;margin-left:5px}.left-tag{left:18px}.right-tag{right:18px}.divider{position:absolute;top:0;bottom:0;width:2px;background:white;z-index:3;transform:translateX(-50%);pointer-events:none;box-shadow:0 0 5px #142f4040}.divider span{position:absolute;top:50%;left:50%;transform:translate(-50%,-50%);width:38px;height:38px;border-radius:50%;display:grid;place-items:center;background:#087f78;border:3px solid #fff;color:#fff;font-size:18px;white-space:nowrap;box-shadow:0 2px 8px #142f4044}.split-input{position:absolute;top:0;height:100%;width:38px;z-index:4;transform:translateX(-50%);opacity:0;cursor:ew-resize;writing-mode:vertical-lr;direction:ltr;touch-action:none}.split-input:focus-visible{opacity:.25;outline:2px solid var(--teal);outline-offset:2px}.map-tools{position:absolute;right:18px;bottom:45px;z-index:5;display:grid;box-shadow:0 2px 10px #142f4020}.map-tools button{width:38px;height:36px;border:0;border-bottom:1px solid #e5edeb;background:white;color:#142f40;font-size:21px;cursor:pointer}.map-tools .fit-button{font-size:11px}.map-caption{position:absolute;bottom:16px;left:18px;color:#607d79;font-size:10px;letter-spacing:.08em;pointer-events:none}.map-caption span{padding:0 4px;color:#a4b7b1}.map-status{position:absolute;inset:0;display:grid;place-items:center;background:#eaf1efbd;color:#345a58;z-index:6;font-size:14px;pointer-events:none}.error{padding:12px 24px;background:#fff6ed;color:#854b2b;font-size:13px}.error button{border:0;background:none;text-decoration:underline;color:inherit;cursor:pointer}.map-footer{display:flex;justify-content:space-between;gap:12px;padding:12px 24px;color:#849692;font-size:11px}.map-footer b{margin-right:5px}.details{margin-top:20px;padding:24px}.detail-heading h2{font-size:18px}.detail-heading p{font-size:12px;color:#8a9a9e}.detail-content{display:grid;grid-template-columns:1fr 1.3fr auto;gap:28px;align-items:center;margin:24px 0}.selected-name span,.comparison>span{display:block;font-size:11px;color:#879a9d;margin-bottom:5px}.selected-name strong{font-family:var(--font-serif);font-size:23px;display:block}.selected-name code,.comparison code{font-size:12px;color:#087f78}.comparison{border-left:1px solid #e4ebe7;padding-left:24px}.comparison strong{font-size:14px}.comparison p{font-size:12px;color:#839397;margin-top:4px}.actions{display:flex;flex-wrap:wrap;gap:8px}.actions a{border:1px solid #d9e7e2;padding:8px 12px;font-size:12px;color:#087f78}.actions a:first-child{background:#087f78;color:white;border-color:#087f78}.empty-detail{display:flex;align-items:center;gap:16px;margin:22px 0;color:#607a80;font-size:14px}.empty-detail>span{display:grid;place-items:center;width:46px;height:46px;background:#eff6f3;color:#087f78;font-size:22px}.empty-detail small{color:#97a7a8}.caution{border-top:1px solid #edf1ee;padding-top:15px;font-size:12px;color:#839397;line-height:1.7}
.label-layer{position:absolute;inset:0;pointer-events:none;overflow:hidden}.map-label{position:absolute;transform:translate(-50%,-50%);color:#142f40;font-size:13px;font-weight:700;white-space:nowrap;line-height:1.2;text-shadow:-1px -1px 2px #faf9f5,1px -1px 2px #faf9f5,-1px 1px 2px #faf9f5,1px 1px 2px #faf9f5,0 0 5px #faf9f5}.case-note{padding:10px 24px;background:#f1f7f4;color:#385d5b;font-size:13px}.case-note strong{color:#087f78;margin-right:12px}.compare-page{padding-top:24px}.intro{margin-bottom:16px}.eyebrow{margin-bottom:6px}.intro h1{font-size:clamp(30px,3vw,40px)}.intro p{margin-top:4px}.controls{padding-top:12px;padding-bottom:12px}.map-heading{padding-top:9px;padding-bottom:9px}.swap-button{margin-left:auto;padding:9px 11px;border:1px solid #c9dfd8;border-radius:var(--radius-control);background:#fff;color:#087f78;font:inherit;font-size:12px;cursor:pointer}.swap-button:hover{background:#eff7f4}.guide-tip{position:absolute;top:54px;left:50%;transform:translateX(-50%);z-index:2;padding:6px 12px;border:1px solid #ffffffb3;border-radius:var(--radius-pill);background:#142f40d9;color:white;font-size:12px;white-space:nowrap;pointer-events:none;box-shadow:0 3px 10px #142f4026}.actions .change-link{background:#087f78;border-color:#087f78;color:white;font-weight:700}
@media(max-width:800px){.compare-page{padding:20px 16px 55px}.intro-note{display:none}.controls{padding:16px;gap:10px}.control-title{width:100%;margin-bottom:5px}.controls label{flex:1 1 115px}.controls select{width:100%;max-width:none}.arrow{display:none}.map-heading{padding:13px 16px}.hint{display:none}.map{height:480px}.map-footer{padding:10px 16px}.detail-content{grid-template-columns:1fr 1fr}.actions{grid-column:1/-1}.details{padding:20px 16px}.swap-button{flex:1 1 100%;justify-content:center}.guide-tip{display:none}}
@media(max-width:480px){.map{height:400px}.year-tag{top:12px;padding:6px 8px}.left-tag{left:10px}.right-tag{right:10px}.map-footer span:last-child{display:none}.detail-content{grid-template-columns:1fr;gap:16px}.comparison{border-left:0;border-top:1px solid #e4ebe7;padding:14px 0 0}.actions{grid-column:auto}}
</style>
