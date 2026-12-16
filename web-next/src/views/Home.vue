<script setup>
import { computed, onMounted, ref, watch } from 'vue'

const year = ref(2026)
const features = ref([])
const loading = ref(true)
const error = ref('')
const active = ref(null)
let requestId = 0
const cache = new Map()
const catalogCache = new Map()
const stats = ref(null)
const statsLoading = ref(true)
const statsError = ref(false)
const colors = ['#b9d8cb', '#99c8b8', '#cbe0d1', '#abd1c1', '#d8e8d9', '#8dbfb0', '#c1d9c8']
const carrier = /覆盖|待核|无省级归属|不统计/

// Albers equal-area conic, standard parallels 25°N and 47°N.
const rad = Math.PI / 180
const n = (Math.sin(25 * rad) + Math.sin(47 * rad)) / 2
const c = Math.cos(25 * rad) ** 2 + 2 * n * Math.sin(25 * rad)
const rho0 = Math.sqrt(c) / n
function project([lon, lat]) {
  const rho = Math.sqrt(Math.max(0, c - 2 * n * Math.sin(lat * rad))) / n
  const theta = n * (lon - 105) * rad
  return [500 + 900 * rho * Math.sin(theta), 835 - 900 * (rho0 - rho * Math.cos(theta))]
}
function linePath(points, close = false, bounds = null) {
  if (!points?.length) return ''
  return points.map((p, i) => {
    const [x, y] = project(p)
    if (bounds && Number.isFinite(x) && Number.isFinite(y)) {
      bounds[0] = Math.min(bounds[0], x)
      bounds[1] = Math.min(bounds[1], y)
      bounds[2] = Math.max(bounds[2], x)
      bounds[3] = Math.max(bounds[3], y)
    }
    return `${i ? 'L' : 'M'}${x.toFixed(1)} ${y.toFixed(1)}`
  }).join('') + (close ? 'Z' : '')
}
function geometryPath(geometry, bounds) {
  if (!geometry) return ''
  if (geometry.type === 'GeometryCollection') return geometry.geometries.map(g => geometryPath(g, bounds)).join('')
  const polygons = geometry.type === 'Polygon' ? [geometry.coordinates] : geometry.type === 'MultiPolygon' ? geometry.coordinates : []
  return polygons.flatMap(poly => poly.map(ring => linePath(ring, true, bounds))).join('')
}
const graticule = []
for (let lon = 80; lon <= 130; lon += 10) {
  graticule.push({ key: `lon${lon}`, d: linePath(Array.from({ length: 101 }, (_, i) => [lon, 3 + i * 0.51])) })
}
for (let lat = 10; lat <= 50; lat += 10) {
  graticule.push({ key: `lat${lat}`, d: linePath(Array.from({ length: 125 }, (_, i) => [73 + i * 0.5, lat])) })
}
const mapLabels = [
  ...[80, 100, 120].map(lon => ({ label: `${lon}°E`, point: project([lon, 53]) })),
  ...[10, 20, 30, 40, 50].map(lat => ({ label: `${lat}°N`, point: project([74, lat]) }))
]
const count = computed(() => features.value.length)
const mapViewBox = computed(() => {
  const boxes = features.value.map(feature => feature.bounds).filter(box => box && box.every(Number.isFinite))
  if (!boxes.length) return '0 0 1000 850'
  const minX = Math.min(...boxes.map(box => box[0]))
  const minY = Math.min(...boxes.map(box => box[1]))
  const maxX = Math.max(...boxes.map(box => box[2]))
  const maxY = Math.max(...boxes.map(box => box[3]))
  const padding = Math.max(maxX - minX, maxY - minY, 1) * 0.065
  return `${minX - padding} ${minY - padding} ${maxX - minX + 2 * padding} ${maxY - minY + 2 * padding}`
})
const ticks = [1949, 1960, 1970, 1980, 1990, 2000, 2010, 2020, 2026]
const progress = computed(() => `${((year.value - 1949) / 77) * 100}%`)
async function loadCatalog(value, id) {
  try {
    let totals = catalogCache.get(value)
    if (!totals) {
      const response = await fetch(`/api/catalog?year=${value}`)
      if (!response.ok) throw new Error(`HTTP ${response.status}`)
      const catalog = await response.json()
      if (catalog.year !== value || !catalog.levels) throw new Error('目录数据格式错误')
      totals = Object.fromEntries(['province', 'prefecture', 'county'].map(level => {
        const items = catalog.levels[level]
        if (!Array.isArray(items) || items.some(item => !Number.isFinite(item.count) || item.count < 0)) throw new Error('目录统计格式错误')
        return [level, items.reduce((sum, item) => sum + item.count, 0)]
      }))
      catalogCache.set(value, totals)
    }
    if (id === requestId) stats.value = totals
  } catch {
    if (id === requestId) statsError.value = true
  } finally {
    if (id === requestId) statsLoading.value = false
  }
}
async function loadYear(value) {
  const id = ++requestId
  stats.value = null
  statsLoading.value = true
  statsError.value = false
  loadCatalog(value, id)
  loading.value = true
  error.value = ''
  active.value = null
  features.value = []
  try {
    let data = cache.get(value)
    if (!data) {
      const response = await fetch(`/api/features?year=${value}&level=province&province=all`)
      if (!response.ok) throw new Error(`HTTP ${response.status}`)
      const collection = await response.json()
      if (collection.type !== 'FeatureCollection' || !Array.isArray(collection.features)) throw new Error('数据格式错误')
      data = collection.features.filter(f => f.geometry && !f.properties?.identity?.isCarrier && !carrier.test(f.properties?.name || '')).map((f, i) => {
        const bounds = [Infinity, Infinity, -Infinity, -Infinity]
        const path = geometryPath(f.geometry, bounds)
        return {
          id: f.properties?.featureId || `${f.properties?.code || i}-${i}`,
          name: f.properties?.name || '未命名', code: f.properties?.code || f.properties?.provinceCode || '',
          path, bounds, color: colors[i % colors.length]
        }
      })
      cache.set(value, data)
    }
    if (id === requestId) features.value = data
  } catch (e) {
    if (id === requestId) error.value = `地图数据加载失败，请检查数据服务后重试。${e.message}`
  } finally {
    if (id === requestId) loading.value = false
  }
}
onMounted(() => loadYear(year.value))
watch(year, (value, _, onCleanup) => {
  ++requestId
  stats.value = null
  statsLoading.value = true
  statsError.value = false
  loading.value = true
  error.value = ''
  active.value = null
  features.value = []
  const timer = setTimeout(() => loadYear(value), 140)
  onCleanup(() => clearTimeout(timer))
})
</script>

<template>
  <div class="home">
    <div class="workspace">
      <div class="hero-side">
        <div class="hero-copy">
          <h1 id="home-title"><span>中国历史</span><span>行政区划</span></h1>
          <p class="years">1949 <span>—</span> 2026</p>
          <p class="intro">按年份查看全国省级行政区划地图。</p>
        </div>

        <div class="actions">
          <a class="primary" :href="`/atlas/?year=${year}`">进入地图 <span aria-hidden="true">→</span></a>
          <a class="secondary" :href="`/download/?year=${year}`">下载数据 <span aria-hidden="true">↓</span></a>
          <a class="change-link" :href="`/changes/?year=${year}`" :aria-label="`查看 ${year} 年区划变更`">
            <span><b>查变更</b><small>{{ year }} 年区划调整</small></span>
            <span class="arrow" aria-hidden="true">→</span>
          </a>
        </div>

        <div class="hero-note" aria-live="polite" :aria-busy="statsLoading">
          <span class="stats-label">{{ year }} 年展示要素</span>
          <span v-if="statsLoading" class="stats-state">统计读取中…</span>
          <span v-else-if="statsError" class="stats-state">统计暂不可用</span>
          <span v-else-if="stats" class="stats-values">省级 <b>{{ stats.province.toLocaleString() }}</b><em>·</em>地级 <b>{{ stats.prefecture.toLocaleString() }}</b><em>·</em>县级 <b>{{ stats.county.toLocaleString() }}</b></span>
        </div>
      </div>

      <div class="map-panel">
        <div class="map-top">
          <div class="map-heading"><strong>{{ year }}</strong><span>年 · 省级行政区划</span></div>
        </div>
        <div class="map-frame" :aria-busy="loading">
          <svg :viewBox="mapViewBox" role="img" :aria-label="`${year}年中国省级行政区划地图`">
            <g class="grid"><path v-for="line in graticule" :key="line.key" :d="line.d" /></g>
            <g class="provinces">
              <path v-for="province in features" :key="province.id" :d="province.path" :fill="province.color" fill-rule="evenodd" tabindex="0" role="img" :aria-label="`${province.name} ${province.code}`" @mouseenter="active = province" @mouseleave="active = null" @focus="active = province" @blur="active = null"><title>{{ province.name }} · {{ province.code }}</title></path>
            </g>
            <g class="map-labels" aria-hidden="true"><text v-for="label in mapLabels" :key="label.label" :x="label.point[0]" :y="label.point[1]">{{ label.label }}</text></g>
          </svg>
          <div v-if="loading" class="map-status">正在读取 {{ year }} 年地图…</div>
          <div v-else-if="error" class="map-status error" role="alert">{{ error }} <button @click="loadYear(year)">重试</button></div>
          <div v-else-if="!count" class="map-status">该年份暂无省级地图数据</div>
          <div v-if="active" class="map-tooltip"><strong>{{ active.name }}</strong><span>{{ active.code }}</span></div>
        </div>
        <div class="map-caption"><span>阿尔伯斯等积圆锥投影</span><span>数据来源：CTAmap</span></div>
      </div>

      <section class="timeline" aria-labelledby="timeline-title">
        <div class="timeline-head">
          <div class="timeline-title">
            <h2 id="timeline-title">时间轴</h2>
            <p>拖动选择年份，地图同步更新</p>
          </div>
          <div class="year-display" aria-live="polite">
            <strong>{{ year }}</strong><span>年</span><i aria-hidden="true"></i>
            <span v-if="loading" class="year-state">读取中</span>
            <span v-else-if="error" class="year-state">数据不可用</span>
            <span v-else>全国 <b>{{ count }}</b> 个省级区划</span>
          </div>
        </div>
        <div class="range-wrap">
          <input v-model.number="year" type="range" min="1949" max="2026" step="1" aria-label="选择地图年份" :style="{ '--progress': progress }">
          <div class="ticks"><button v-for="tick in ticks" :key="tick" type="button" :class="{ selected: year === tick }" @click="year = tick">{{ tick }}</button></div>
        </div>
        <div class="timeline-bottom">
          <span class="timeline-range">覆盖 1949—2026 年</span>
          <a class="atlas-link" :href="`/atlas/?year=${year}`">查看 {{ year }} 年完整地图 <span aria-hidden="true">→</span></a>
        </div>
      </section>
    </div>

    <nav class="more-links" aria-label="更多入口">
      <span>更多</span>
      <a :href="`/compare/?year=2018&to=2019&province=370000&level=prefecture`">双年对照</a>
      <a :href="`/edit/?year=${year}`">协作修订</a>
      <a href="/guide/">使用文档</a>
    </nav>
  </div>
</template>

<style scoped>
.home{width:100%;max-width:1320px;margin:0 auto;padding:0 32px}
.workspace{display:grid;grid-template-columns:310px minmax(0,1fr);grid-template-areas:"side map" "timeline map";column-gap:38px;align-items:start;padding:36px 0 0}
.hero-side{grid-area:side;display:flex;flex-direction:column;gap:26px;min-width:0;padding-top:22px}
.hero-copy h1{max-width:260px;font-family:var(--font-serif);font-size:clamp(35px,3.1vw,44px);font-weight:700;line-height:1.3;letter-spacing:.02em;color:#142f40;margin:0}
.hero-copy h1 span{display:block;white-space:nowrap}
.years{font-family:var(--font-sans);font-size:16px;font-weight:600;letter-spacing:.08em;color:#087f78;margin-top:10px;font-variant-numeric:tabular-nums}
.years span{color:#9ab0ac;margin:0 2px}
.intro{margin-top:16px;color:#5f747c;font-size:14px;line-height:1.7;max-width:240px}

.actions{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.actions a{display:inline-flex;align-items:center;justify-content:center;gap:8px;min-height:46px;padding:0 12px;border-radius:10px;font-size:14px;font-weight:600;white-space:nowrap;transition:background .16s ease,color .16s ease,border-color .16s ease,transform .16s ease}
.actions .primary{background:#087f78;color:#fff;box-shadow:0 6px 16px rgba(8,127,120,.18)}
.actions .primary:hover{background:#05635e;color:#fff}
.actions .secondary{background:#fff;border:1px solid #cddbd4;color:#142f40}
.actions .secondary:hover{border-color:#87c4b6;background:#f6fbf9;color:#05635e}
.actions .change-link{grid-column:1/-1;justify-content:space-between;min-height:54px;padding:9px 14px;border:1px solid #b9ded4;background:#eef8f5;color:#05635e;text-align:left}
.actions .change-link:hover{border-color:#84c7b9;background:#e3f4ef;color:#04544f}
.actions .change-link>span:first-child{display:flex;flex-direction:column;line-height:1.35}
.actions .change-link b{font-size:14px;font-weight:700}
.actions .change-link small{margin-top:2px;color:#5d827c;font-size:11.5px;font-weight:500}
.actions .change-link .arrow{font-size:18px;line-height:1;transition:transform .16s ease}
.actions .change-link:hover .arrow{transform:translateX(2px)}

.hero-note{display:flex;flex-wrap:wrap;align-items:center;gap:6px 10px;margin-top:0;padding-top:18px;border-top:1px solid #dfe6e0;color:#6d838a;font-size:12px;line-height:1.5}
.hero-note .stats-label{font-weight:600;color:#087f78;white-space:nowrap}
.hero-note .stats-state{color:#7e9399}
.hero-note .stats-values{display:flex;align-items:center;flex-wrap:wrap;gap:2px 5px;color:#667e85}
.stats-values b{font-family:var(--font-sans);font-size:13px;font-weight:700;color:#142f40;font-variant-numeric:tabular-nums}
.stats-values em{font-style:normal;color:#b0c0bb;margin:0 2px}

.map-panel{grid-area:map;min-width:0;display:flex;flex-direction:column;background:#fff;border:1px solid #dbe4de;border-radius:18px;box-shadow:0 14px 40px rgba(20,47,64,.07),0 1px 2px rgba(20,47,64,.04);overflow:hidden}
.map-top{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:16px 20px 10px}
.map-heading{display:flex;align-items:baseline;gap:6px;color:#637a83;font-size:13px;white-space:nowrap}
.map-heading strong{font-family:var(--font-sans);font-size:19px;font-weight:700;color:#142f40;letter-spacing:-.01em;font-variant-numeric:tabular-nums}
.map-change{display:inline-flex;align-items:center;gap:5px;min-height:32px;padding:0 13px;border-radius:999px;background:#edf7f4;color:#05635e;font-size:13px;font-weight:600;white-space:nowrap;transition:background .16s ease,color .16s ease}
.map-change:hover{background:#dcf1eb;color:#04544f}
.map-frame{position:relative;margin:0 12px;border-radius:12px;background:linear-gradient(180deg,#f5faf7 0%,#f9fcfa 55%,#fff 100%);overflow:hidden}
.map-frame svg{display:block;width:100%;height:clamp(440px,67vh,620px)}
.grid path{fill:none;stroke:#c8d9d2;stroke-width:.8;opacity:.6}
.provinces path{stroke:#fff;stroke-width:1.05;vector-effect:non-scaling-stroke;transition:fill .16s ease,filter .16s ease;cursor:pointer}
.provinces path:hover,.provinces path:focus{fill:#087f78;filter:drop-shadow(0 2px 4px rgba(20,47,64,.25));outline:none}
.provinces path:focus-visible{stroke:#142f40;stroke-width:1.8}
.map-labels{font:10px var(--font-sans);fill:#8fa79f;letter-spacing:.02em}
.map-status{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;padding:24px;text-align:center;color:#55726a;font-size:14px;background:rgba(247,251,249,.74)}
.map-status.error{flex-direction:column;gap:8px}
.map-status button{border:0;background:none;color:#087f78;font:inherit;font-weight:600;text-decoration:underline;cursor:pointer}
.map-tooltip{position:absolute;right:16px;bottom:16px;padding:8px 12px;border-radius:10px;background:#142f40;color:#fff;box-shadow:0 8px 22px rgba(20,47,64,.22);pointer-events:none}
.map-tooltip strong{display:block;font-size:13px;font-weight:600;line-height:1.4}
.map-tooltip span{display:block;margin-top:1px;color:#bcd1ca;font-size:11px;line-height:1.4;font-variant-numeric:tabular-nums}
.map-caption{display:flex;justify-content:space-between;gap:12px;padding:11px 20px 13px;color:#7e9298;font-size:12px;line-height:1.5}

.timeline{grid-area:timeline;margin-top:28px;padding:22px 0 8px;border-top:1px solid #d9e2db}
.timeline-head{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:12px}
.timeline-title{display:flex;flex-direction:column;gap:4px;min-width:0}
.timeline-title h2{font-family:var(--font-sans);font-size:18px;font-weight:650;line-height:1.4;letter-spacing:0;color:#142f40;margin:0;white-space:nowrap}
.timeline-title p{font-size:13px;color:#788e93;line-height:1.5}
.year-display{display:flex;align-items:baseline;gap:6px;white-space:nowrap;color:#667e86;font-size:13px;line-height:1.4}
.year-display strong{font-family:var(--font-sans);font-size:34px;line-height:1;font-weight:650;letter-spacing:-.02em;color:#087f78;font-variant-numeric:tabular-nums}
.year-display b{color:#142f40;font-size:16px;font-weight:650;font-variant-numeric:tabular-nums}
.year-display i{width:1px;height:16px;background:#d5dfd8;margin:0 8px;align-self:center}
.year-display .year-state{color:#789096}
.range-wrap{margin-top:18px}
.range-wrap input{display:block;width:100%;height:32px;margin:0;appearance:none;background:linear-gradient(to right,#087f78 0,#087f78 var(--progress),#d9e4dd var(--progress),#d9e4dd 100%) center / 100% 4px no-repeat;cursor:pointer;touch-action:pan-y}
.range-wrap input::-webkit-slider-thumb{appearance:none;width:20px;height:20px;border-radius:50%;background:#087f78;border:3px solid #fff;box-shadow:0 0 0 1px #087f78,0 2px 6px rgba(8,127,120,.25)}
.range-wrap input::-moz-range-thumb{width:14px;height:14px;border-radius:50%;background:#087f78;border:3px solid #fff;box-shadow:0 0 0 1px #087f78,0 2px 6px rgba(8,127,120,.25)}
.range-wrap input:focus-visible{outline:2px solid #087f78;outline-offset:5px;border-radius:2px}
.ticks{display:flex;justify-content:space-between;margin-top:4px}
.ticks button{min-width:32px;min-height:32px;padding:0 2px;border:0;border-radius:6px;background:none;color:#7e949b;font:12px var(--font-sans);cursor:pointer;transition:color .16s ease,background .16s ease}
.ticks button:hover{color:#087f78;background:#eef7f4}
.ticks button.selected{color:#087f78;font-weight:700}
.timeline-bottom{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:4px 12px;margin-top:12px;color:#85999e;font-size:12px}
.atlas-link{display:inline-flex;align-items:center;gap:6px;min-height:32px;font-size:13px;font-weight:600;color:#05635e;white-space:nowrap}
.atlas-link:hover{color:#087f78;text-decoration:underline}

.more-links{display:flex;align-items:center;flex-wrap:wrap;gap:4px 18px;padding:8px 2px 24px;color:#8a9ca0;font-size:13px}
.more-links>span{color:#97a8ac}
.more-links a{display:inline-flex;align-items:center;min-height:32px;color:#496875}
.more-links a:hover{color:#087f78;text-decoration:underline}

@media(max-width:1040px){
  .workspace{grid-template-columns:280px minmax(0,1fr);column-gap:26px}
  .hero-copy h1{font-size:36px}
  .actions{gap:8px}
  .actions a{font-size:13px;padding:0 8px}
  .actions .change-link{padding:8px 11px}
  .map-frame svg{height:clamp(420px,60vh,560px)}
}

@media(max-width:800px){
  .home{padding:0 16px}
  .workspace{grid-template-columns:minmax(0,1fr);grid-template-areas:"copy" "map" "actions" "timeline" "note";row-gap:14px;padding-top:16px}
  .hero-side{display:contents}
  .hero-copy{grid-area:copy;display:flex;align-items:baseline;justify-content:space-between;flex-wrap:wrap;gap:4px 12px}
  .hero-copy h1{max-width:none;font-size:26px;line-height:1.3;letter-spacing:-.01em;white-space:nowrap}
  .hero-copy h1 span{display:inline}
  .years{margin-top:0;font-size:13px;letter-spacing:.04em;white-space:nowrap}
  .intro{display:none}

  .map-panel{grid-area:map;border-radius:14px}
  .map-top{padding:11px 12px 6px}
  .map-heading{font-size:12px}
  .map-heading strong{font-size:17px}
  .map-change{min-height:32px;padding:0 10px;font-size:12px}
  .map-frame{margin:0 6px;border-radius:10px}
  .map-frame svg{width:100%;height:auto}
  .map-caption{padding:8px 12px 10px;font-size:10.5px}
  .map-tooltip{right:10px;bottom:10px}

  .actions{grid-area:actions;grid-template-columns:1fr 1fr;gap:10px;margin-top:0}
  .actions a{min-height:48px;padding:0 12px;font-size:14px}
  .actions .change-link{grid-column:1/-1;min-height:50px;padding:10px 14px}
  .actions .change-link b{font-size:15px}
  .actions .change-link small{font-size:12px}

  .timeline{grid-area:timeline;margin-top:6px;padding:18px 0 20px}
  .timeline-head{align-items:baseline;gap:10px}
  .timeline-title{gap:0}
  .timeline-title h2{font-size:17px}
  .timeline-title p{display:none}
  .year-display{gap:5px;font-size:12px}
  .year-display strong{font-size:27px}
  .year-display b{font-size:14px}
  .year-display i{margin:0 4px;height:14px}
  .range-wrap{margin-top:18px}
  .ticks button:nth-child(even){display:none}
  .timeline-bottom{margin-top:8px}
  .timeline-range{font-size:11.5px}

  .hero-note{grid-area:note;gap:4px 8px;margin-top:0;padding:12px 14px;border:1px solid #e1e8e3;border-radius:12px;background:#fff;font-size:12.5px}
  .more-links{gap:4px 14px;padding:6px 0 22px;font-size:12.5px}
}

@media(max-width:380px){
  .hero-copy h1{font-size:24px}
  .years{font-size:12px}
  .map-caption{gap:8px}
}
</style>
