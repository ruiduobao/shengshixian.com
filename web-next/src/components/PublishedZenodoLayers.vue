<script setup>
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import published from '../published/published-zenodo-22179207.json'

const levels = [
  { value: 'province', label: '省级' },
  { value: 'prefecture', label: '地级' },
  { value: 'county', label: '县级' }
]
const LEVEL_VALUES = levels.map(item => item.value)
const years = Array.from({ length: 27 }, (_, i) => 2026 - i)
const FIRST_PUBLISHED_YEAR = 2000
const LAST_PUBLISHED_YEAR = 2026

// 出版目录只读取同源 D1 接口；响应字段与既有出版清单一致，URL 仅限固定
// Zenodo 记录官方 content 路径。接口未部署、本机无路由或响应不合法时，
// 回落到随包既有 81 条 Zenodo 外链，作为部署前与本机兼容数据。
const CATALOG_API_PATH = '/api/map-catalog'
const CATALOG_SCHEMA = 'ctamap.map-catalog.v1'
const CATALOG_KEYS = ['schema', 'record_id', 'doi', 'source_sha256', 'layers']
const LAYER_KEYS = ['year', 'level', 'format', 'filename', 'url', 'bytes', 'record_md5']
const PUBLISHED_RECORD_ID = Number(published.record_id)
const PUBLISHED_DOI = published.doi
const ZENODO_FILE_PREFIX = `https://zenodo.org/api/records/${PUBLISHED_RECORD_ID}/files/`
const ZENODO_FILE_SUFFIX = '/content'
const CATALOG_TIMEOUT_MS = 5000
const SHA256_RE = /^[0-9a-f]{64}$/i
const MD5_RE = /^[0-9a-f]{32}$/i

function isPlainObject(value) {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value)
}

function hasExactKeys(value, keys) {
  if (!isPlainObject(value)) return false
  const actual = Object.keys(value)
  return actual.length === keys.length && keys.every(key => Object.prototype.hasOwnProperty.call(value, key))
}

function isValidPublishedLayer(raw, expectedYear) {
  if (!hasExactKeys(raw, LAYER_KEYS)) return false
  if (!Number.isInteger(raw.year) || raw.year !== expectedYear) return false
  if (!LEVEL_VALUES.includes(raw.level)) return false
  if (raw.format !== 'gpkg') return false
  // 固定记录的文件名只允许 T{year}_{level}.gpkg；拒绝编码路径（%2e/%2f）与错年/错层名称。
  if (typeof raw.filename !== 'string' || raw.filename !== `T${expectedYear}_${raw.level}.gpkg`) return false
  if (typeof raw.url !== 'string' || raw.url !== `${ZENODO_FILE_PREFIX}${raw.filename}${ZENODO_FILE_SUFFIX}`) return false
  if (!Number.isSafeInteger(raw.bytes) || raw.bytes <= 0) return false
  if (typeof raw.record_md5 !== 'string' || !MD5_RE.test(raw.record_md5)) return false
  return true
}

function parseCatalogPayload(payload, expectedYear) {
  if (!hasExactKeys(payload, CATALOG_KEYS)) return null
  if (payload.schema !== CATALOG_SCHEMA) return null
  if (payload.record_id !== PUBLISHED_RECORD_ID) return null
  if (payload.doi !== PUBLISHED_DOI) return null
  if (typeof payload.source_sha256 !== 'string' || !SHA256_RE.test(payload.source_sha256)) return null
  if (!Array.isArray(payload.layers) || payload.layers.length > LEVEL_VALUES.length) return null
  const seenLevels = new Set()
  const rows = []
  for (const raw of payload.layers) {
    if (!isValidPublishedLayer(raw, expectedYear)) return null
    if (seenLevels.has(raw.level)) return null
    seenLevels.add(raw.level)
    rows.push({
      year: raw.year,
      level: raw.level,
      format: raw.format,
      filename: raw.filename,
      url: raw.url,
      bytes: raw.bytes,
      record_md5: raw.record_md5
    })
  }
  return rows
}

function localLayersForYear(value) {
  return published.layers.filter(row =>
    row.year === value && row.level && LEVEL_VALUES.includes(row.level) && row.format === 'gpkg'
  )
}

const year = ref(null)
const level = ref('province')
const requestedYear = ref(null)
const catalog = ref({ state: 'idle', year: null, layers: [] })
let requestId = 0
let catalogController = null

function abortCatalogRequest() {
  if (catalogController) {
    const controller = catalogController
    catalogController = null
    controller.abort()
  }
}

async function loadPublishedYear(value) {
  abortCatalogRequest()
  const id = ++requestId
  const requested = value
  if (requested === null) {
    catalog.value = { state: 'idle', year: null, layers: [] }
    return
  }
  catalog.value = { state: 'loading', year: requested, layers: [] }
  const controller = new AbortController()
  catalogController = controller
  let timedOut = false
  const timer = setTimeout(() => {
    timedOut = true
    controller.abort()
  }, CATALOG_TIMEOUT_MS)
  try {
    const response = await fetch(`${CATALOG_API_PATH}?year=${requested}`, {
      method: 'GET',
      cache: 'no-store',
      credentials: 'same-origin',
      redirect: 'error',
      headers: { Accept: 'application/json' },
      signal: controller.signal
    })
    if (id !== requestId) return
    if (controller.signal.aborted) {
      if (timedOut) throw new Error('出版目录请求超时')
      return
    }
    if (!response.ok) throw new Error(`HTTP ${response.status}`)
    // 同源信任：拒绝重定向或跨源响应（相对路径请求 + redirect:error 双重约束）。
    if (response.redirected) throw new Error('响应发生重定向')
    if (response.url) {
      const responseUrl = new URL(response.url, window.location.href)
      if (responseUrl.origin !== window.location.origin) throw new Error('响应来源与页面不同源')
    }
    const payload = await response.json()
    if (id !== requestId) return
    if (controller.signal.aborted) {
      if (timedOut) throw new Error('出版目录请求超时')
      return
    }
    const layers = parseCatalogPayload(payload, requested)
    if (!layers) throw new Error('出版目录响应无效')
    catalog.value = { state: 'api', year: requested, layers }
  } catch {
    // 用户切换/卸载导致的取消不回落；页面内超时或接口异常则回落到既有 81 外链。
    if (id !== requestId || (controller.signal.aborted && !timedOut)) return
    catalog.value = { state: 'fallback', year: requested, layers: localLayersForYear(requested) }
  } finally {
    clearTimeout(timer)
    if (catalogController === controller) catalogController = null
  }
}

function readYear() {
  const values = new URLSearchParams(window.location.search).getAll('year')
  const raw = values.length === 1 ? values[0] : ''
  const value = /^\d{4}$/.test(raw) ? Number(raw) : null
  requestedYear.value = value
  year.value = value >= FIRST_PUBLISHED_YEAR && value <= LAST_PUBLISHED_YEAR ? value : null
}
watch(year, (value) => { void loadPublishedYear(value) })
onMounted(() => { readYear(); window.addEventListener('popstate', readYear) })
onUnmounted(() => {
  requestId += 1
  abortCatalogRequest()
  window.removeEventListener('popstate', readYear)
})

const selectedLevelLabel = computed(() => levels.find(item => item.value === level.value)?.label || '')
const catalogReady = computed(() =>
  (catalog.value.state === 'api' || catalog.value.state === 'fallback')
  && year.value !== null
  && catalog.value.year === Number(year.value)
)
const selected = computed(() => {
  if (year.value === null) return null
  if (catalog.value.state !== 'api' && catalog.value.state !== 'fallback') return null
  if (catalog.value.year !== Number(year.value)) return null
  return catalog.value.layers.find(row =>
    row.year === Number(year.value) && row.level === level.value && row.format === 'gpkg'
  ) || null
})
const size = computed(() => selected.value ? (selected.value.bytes / 1048576).toFixed(1) + ' MiB' : '')
</script>

<template>
  <section class="published-layers" aria-labelledby="published-layers-title">
    <h2 id="published-layers-title">出版版本 · 逐年三级原文件</h2>
    <p>CTAmap v2.0（2000–2026），直接下载 Zenodo 出版记录中的 GeoPackage，保留该版本的坐标和字段。研究版及修正另列。</p>
    <p v-if="year === null && requestedYear !== null && (requestedYear < 2000 || requestedYear > 2026)" role="status">{{ requestedYear }} 年不在出版版本范围内；请选择 2000–2026 年。</p>
    <div class="published-layers__controls">
      <label for="published-year">年份</label>
      <select id="published-year" v-model.number="year">
        <option :value="null" disabled>请选择年份</option>
        <option v-for="item in years" :key="item" :value="item">{{ item }}</option>
      </select>
      <label for="published-level">层级</label>
      <select id="published-level" v-model="level">
        <option v-for="item in levels" :key="item.value" :value="item.value">{{ item.label }}</option>
      </select>
    </div>
    <p v-if="catalog.state === 'loading' && year !== null" role="status">正在读取 {{ year }} 年出版目录…</p>
    <template v-else-if="selected">
      <a class="published-layers__download" :href="selected.url" target="_blank" rel="noopener noreferrer">下载 {{ year }} 年{{ selectedLevelLabel }} GeoPackage</a>
      <p class="published-layers__details">{{ selected.filename }} · {{ size }} · {{ selected.bytes }} 字节<br>记录 MD5：<code>{{ selected.record_md5 }}</code></p>
    </template>
    <p v-else-if="catalogReady && year !== null" role="status">{{ year }} 年{{ selectedLevelLabel }}暂无已出版文件，不提供下载链接。</p>
    <p v-else-if="requestedYear === null" role="status">请选择 2000–2026 年。</p>
    <p>引用与 CC BY 4.0 许可见<a :href="published.doi" target="_blank" rel="noopener noreferrer">出版记录</a>；村级等第三方输入的衍生权利仍待核实。</p>
  </section>
</template>

<style scoped>
.published-layers { margin: 1.5rem 0; padding: 1rem; border: 1px solid #ccd6e0; border-radius: .5rem; }
.published-layers__controls { display: flex; flex-wrap: wrap; align-items: center; gap: .5rem; margin: .8rem 0; }
.published-layers__controls select { min-height: 2.75rem; min-width: 6rem; max-width: 100%; }
.published-layers__download { display: inline-block; padding: .5rem 0; overflow-wrap: anywhere; }
.published-layers__details { overflow-wrap: anywhere; font-size: .9em; }
@media (max-width: 480px) { .published-layers__controls { display: grid; grid-template-columns: auto minmax(0, 1fr); } .published-layers__controls select { width: 100%; } }
</style>
