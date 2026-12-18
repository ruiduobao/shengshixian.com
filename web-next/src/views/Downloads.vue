<script setup>
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import AnnualFormat from '../components/AnnualFormat.vue'
import BatchDownload from '../components/BatchDownload.vue'
import PublishedZenodoLayers from '../components/PublishedZenodoLayers.vue'

/*
 * 数据下载页。
 * 文件清单只读取 GET /api/files：
 *   { files: [{ year, bytes, version, url }] }
 * 下载使用同源 /api/download?year=YYYY&format=...。
 */

const SEGMENT_DEFS = [
  { key: '1949-1979', from: 1949, to: 1979 },
  { key: '1980-1989', from: 1980, to: 1989 },
  { key: '1990-1999', from: 1990, to: 1999 },
  { key: '2000-2009', from: 2000, to: 2009 },
  { key: '2010-2019', from: 2010, to: 2019 },
  { key: '2020-2029', from: 2020, to: 2029 }
]

const files = ref([])
const loading = ref(true)
const error = ref('')
const selectedYear = ref(null)
const formatLabels = { gpkg: 'GeoPackage', shp: 'Shapefile', kml: 'KML', geojson: 'GeoJSON' }
function readFormatParam() {
  const value = new URLSearchParams(window.location.search).get('format')
  return Object.hasOwn(formatLabels, value) ? value : 'gpkg'
}
const selectedFormat = ref(readFormatParam())
const formatLabel = computed(() => formatLabels[selectedFormat.value])
const activeSegment = ref('')
const statusMessage = ref('')
let requestId = 0
let sizeController = null
let sizeRequestId = 0
let sizePromise = null
let sizeRequestKey = ''

function validSize(value) {
  return Number.isSafeInteger(value) && value >= 0 ? value : null
}

function fileSize(file, format = selectedFormat.value) {
  return format === 'gpkg' ? file.bytes : file.formats[format]?.size ?? null
}

function sizeText(file, format = selectedFormat.value) {
  const bytes = fileSize(file, format)
  if (bytes !== null) return formatSize(bytes)
  const state = file.sizeStates[format]
  return state === 'loading' ? '正在计算…' : state === 'error' ? '计算失败，可重试' : format === 'gpkg' ? '清单未提供大小' : file.year === selectedYear.value && format === selectedFormat.value ? '等待计算…' : '选择该年计算'
}

function calculateSelectedSize() {
  const file = selectedFile.value
  const format = selectedFormat.value
  if (!file || format === 'gpkg' || fileSize(file, format) !== null) return Promise.resolve()
  const key = `${file.year}:${format}`
  if (sizePromise) {
    if (sizeRequestKey === key) return sizePromise
    return sizePromise.then(() => {
      if (selectedFile.value === file && selectedFormat.value === format) return calculateSelectedSize()
    })
  }
  const controller = new AbortController()
  sizeController = controller
  sizeRequestKey = key
  const id = ++sizeRequestId
  file.sizeStates[format] = 'loading'
  sizePromise = (async () => {
    try {
      const response = await fetch(`/api/download?${new URLSearchParams({ year: String(file.year), format })}`, { method: 'HEAD', cache: 'no-store', redirect: 'error', signal: controller.signal })
      if (!response.ok) throw new Error(`HTTP ${response.status}`)
      const length = response.headers.get('Content-Length')
      const bytes = length !== null && /^\d+$/.test(length) ? validSize(Number(length)) : null
      if (bytes === null) throw new Error('响应缺少有效大小')
      if (id !== sizeRequestId) return
      file.formats[format] = { size: bytes }
      delete file.sizeStates[format]
    } catch (err) {
      if (id === sizeRequestId && err.name !== 'AbortError') file.sizeStates[format] = 'error'
    } finally {
      if (id === sizeRequestId) {
        sizeController = null
        sizePromise = null
        sizeRequestKey = ''
      }
    }
  })()
  return sizePromise
}

watch([selectedYear, selectedFormat, files], calculateSelectedSize)

function normalizeFile(raw) {
  const year = Number(raw && raw.year)
  if (!Number.isInteger(year) || year < 1949 || year > 2026) return null
  const rawBytes = raw && raw.bytes
  const bytes = rawBytes === null || rawBytes === undefined || rawBytes === '' ? null : Number(rawBytes)
  return {
    year,
    bytes: validSize(bytes),
    version: typeof raw.version === 'string' && raw.version.trim() ? raw.version : '未标明',
    formats: Object.fromEntries(['kml', 'shp', 'geojson'].map(format => [format, { size: validSize(raw.formats?.[format]?.size) }])),
    sizeStates: {}
  }
}

const sortedFiles = computed(() => files.value)

const segments = computed(() => {
  const result = []
  const knownYears = new Set()
  for (const def of SEGMENT_DEFS) {
    const years = sortedFiles.value.filter((file) => file.year >= def.from && file.year <= def.to)
    if (!years.length) continue
    const first = years[0].year
    const last = years[years.length - 1].year
    result.push({ key: def.key, label: first === last ? String(first) : `${first}–${last}`, years, count: years.length })
    years.forEach((file) => knownYears.add(file.year))
  }
  const rest = sortedFiles.value.filter((file) => !knownYears.has(file.year))
  if (rest.length) {
    result.push({ key: 'other', label: `${rest[0].year}–${rest[rest.length - 1].year}`, years: rest, count: rest.length })
  }
  return result
})

const currentSegment = computed(() => {
  return segments.value.find((segment) => segment.key === activeSegment.value) || segments.value[0] || { key: '', label: '', years: [], count: 0 }
})

const visibleYears = computed(() => [...currentSegment.value.years].reverse())

const selectedFile = computed(() => sortedFiles.value.find((file) => file.year === selectedYear.value) || null)

const totalBytes = computed(() => sortedFiles.value.some((file) => fileSize(file) === null)
  ? null
  : sortedFiles.value.reduce((sum, file) => sum + fileSize(file), 0))

function formatSize(bytes) {
  if (bytes === null || bytes === undefined || !Number.isFinite(Number(bytes))) return '体积未知'
  let value = Number(bytes)
  if (value < 0) return '体积未知'
  const units = ['字节', 'KB', 'MB', 'GB', 'TB']
  let index = 0
  while (value >= 1024 && index < units.length - 1) {
    value /= 1024
    index += 1
  }
  const digits = value >= 100 ? 0 : value >= 10 ? 1 : 2
  return `${value.toFixed(index === 0 ? 0 : digits)} ${units[index]}`
}

function downloadUrl(file) {
  return `/api/download?${new URLSearchParams({ year: String(file.year), format: selectedFormat.value })}`
}

function fileName(file) {
  return selectedFormat.value === 'gpkg'
    ? `CTAmap_${file.year}.gpkg`
    : `CTAmap_${file.year}_${selectedFormat.value}.zip`
}

function updateUrl(year) {
  const url = new URL(window.location.href)
  if (year !== null) url.searchParams.set('year', String(year))
  url.searchParams.set('format', selectedFormat.value)
  window.history.replaceState(null, '', url)
}

let syncingUrl = false
watch(selectedFormat, () => {
  if (!syncingUrl) updateUrl(selectedYear.value)
}, { flush: 'sync' })

function readYearParam() {
  const raw = new URLSearchParams(window.location.search).get('year')
  if (!raw) return null
  const year = Number(raw)
  return Number.isInteger(year) ? year : null
}

function selectYear(year, options = {}) {
  const file = sortedFiles.value.find((item) => item.year === Number(year))
  if (!file) return
  selectedYear.value = file.year
  const segment = segments.value.find((item) => item.years.some((entry) => entry.year === file.year))
  if (segment) activeSegment.value = segment.key
  if (options.updateUrl !== false) updateUrl(file.year)
  statusMessage.value = `已选择 ${file.year} 年。`
}

function selectSegment(segment) {
  activeSegment.value = segment.key
  if (segment.years.some((file) => file.year === selectedYear.value)) {
    statusMessage.value = `正在浏览 ${segment.label} 年段，当前选年 ${selectedYear.value} 年。`
    return
  }
  const latest = segment.years[segment.years.length - 1]
  if (latest) selectYear(latest.year)
}

async function loadFiles() {
  const currentRequest = ++requestId
  loading.value = true
  error.value = ''
  try {
    const response = await fetch('/api/files', {
      cache: 'no-store',
      headers: { Accept: 'application/json' }
    })
    if (!response.ok) throw new Error(`请求失败（HTTP ${response.status}）`)
    const payload = await response.json()
    if (!payload || !Array.isArray(payload.files)) {
      throw new Error('文件清单格式不正确')
    }
    const byYear = new Map()
    for (const raw of payload.files) {
      const file = normalizeFile(raw)
      if (file) byYear.set(file.year, file)
    }
    const nextFiles = [...byYear.values()].sort((a, b) => a.year - b.year)
    if (currentRequest !== requestId) return
    files.value = nextFiles
    if (!nextFiles.length) {
      selectedYear.value = null
      loading.value = false
      return
    }
    const requested = readYearParam()
    const initial = nextFiles.find((file) => file.year === requested) || nextFiles[nextFiles.length - 1]
    selectYear(initial.year)
    loading.value = false
  } catch (err) {
    if (currentRequest !== requestId) return
    error.value = `无法读取文件清单：${err && err.message ? err.message : '未知错误'}。请稍后重试。`
    loading.value = false
  }
}

function syncFromUrl() {
  const requested = readYearParam()
  syncingUrl = true
  try {
    selectedFormat.value = readFormatParam()
    if (requested !== null && files.value.some((file) => file.year === requested)) {
      selectYear(requested, { updateUrl: false })
    }
  } finally {
    syncingUrl = false
  }
}

onMounted(() => {
  loadFiles()
  window.addEventListener('popstate', syncFromUrl)
})

onUnmounted(() => {
  requestId += 1
  sizeRequestId += 1
  sizeController?.abort()
  window.removeEventListener('popstate', syncFromUrl)
})
</script>

<template>
  <div class="downloads">
    <header class="page-head">
      <h1>下载年度行政区划数据</h1>
      <p class="lede">选择年份和格式，下载当年行政区划数据。年度包为发布快照，不含后续协作修订。</p>
    </header>

    <PublishedZenodoLayers />

    <p v-if="loading" class="state" role="status">正在读取文件清单…</p>

    <div v-else-if="error" class="state state--error" role="alert">
      <p>{{ error }}</p>
      <button type="button" class="button button--quiet" @click="loadFiles">重新读取</button>
    </div>

    <p v-else-if="!sortedFiles.length" class="state" role="status">
      暂未提供可下载的年度文件，请稍后重试。
    </p>

    <template v-else>
      <section v-if="selectedFile" class="selection" aria-labelledby="selection-title">
        <div class="selection__year">
          <label for="quick-year" id="selection-title" class="field-label">选择年份</label>
          <select id="quick-year" class="quick-year" :value="selectedYear" @change="selectYear($event.target.value)">
            <option v-for="file in [...sortedFiles].reverse()" :key="file.year" :value="file.year">{{ file.year }} 年</option>
          </select>
          <p class="selection__number">{{ selectedYear }}<span>年</span></p>
          <p class="selection__batch">省 / 市 / 县三层</p>
        </div>
        <div class="selection__facts">
          <AnnualFormat v-model="selectedFormat" />
          <p class="panel-label">文件信息</p>
          <dl class="facts" aria-label="当前年度的文件信息">
            <div class="fact">
              <dt>大小</dt>
              <dd>{{ sizeText(selectedFile) }} <button v-if="selectedFile.sizeStates[selectedFormat] === 'error'" type="button" @click="calculateSelectedSize">重试</button></dd>
            </div>
            <div class="fact">
              <dt>格式</dt>
              <dd>{{ formatLabel }}{{ selectedFormat === 'gpkg' ? '' : ' · ZIP' }}</dd>
            </div>
          </dl>
        </div>

        <div class="selection__actions">
          <a
            class="button button--primary download-cta"
            :href="downloadUrl(selectedFile)"
            :download="fileName(selectedFile)"
          >
            <span class="download-cta__title">一键下载 {{ selectedFile.year }} 年数据</span>
            <span class="download-cta__meta">{{ formatLabel }} · {{ sizeText(selectedFile) }}</span>
          </a>
          <BatchDownload :year="selectedYear" :format="selectedFormat" :files="sortedFiles" :calculate-size="calculateSelectedSize" @select-year="selectYear" @retry-size="calculateSelectedSize" @refresh-files="loadFiles" />
          <a class="text-link" :href="`/years/${selectedFile.year}/`">查看 {{ selectedFile.year }} 年资料 →</a>
        </div>
      </section>

      <section class="browse" aria-labelledby="browse-title">
        <div class="section-head">
          <h2 id="browse-title">按年份选择</h2>
          <p class="section-meta">共 {{ sortedFiles.length }} 个年度 · 合计 {{ totalBytes === null ? '待补齐所有年度大小' : formatSize(totalBytes) }}</p>
        </div>

        <div class="segments" role="group" aria-label="选择年份区间">
          <button
            v-for="segment in segments"
            :key="segment.key"
            type="button"
            class="segment"
            :class="{ 'segment--active': currentSegment.key === segment.key }"
            :aria-pressed="currentSegment.key === segment.key ? 'true' : 'false'"
            @click="selectSegment(segment)"
          >
            <span>{{ segment.label }}</span>
            <span class="segment__count">{{ segment.count }}</span>
          </button>
        </div>

        <ul class="year-list">
          <li
            v-for="file in visibleYears"
            :key="file.year"
            class="year-card"
            :class="{ 'year-card--active': selectedYear === file.year }"
          >
            <button
              type="button"
              class="year-card__select"
              :aria-pressed="selectedYear === file.year ? 'true' : 'false'"
              :title="`${file.year} 年 · ${formatLabel} · ${sizeText(file)}`"
              @click="selectYear(file.year)"
            >
              <span class="year-card__year">{{ file.year }}</span>
              <span class="year-card__meta">
                <span>{{ sizeText(file) }}</span>
                <span class="dot" aria-hidden="true"></span>
                <span>{{ formatLabel }}</span>
                <span v-if="selectedYear === file.year" class="year-card__current">当前</span>
              </span>
            </button>
            <a
              class="year-card__download"
              :href="downloadUrl(file)"
              :download="fileName(file)"
              :aria-label="`下载 ${file.year} 年 ${formatLabel}`"
            >下载</a>
          </li>
        </ul>
      </section>

      <footer class="page-foot">
        <details class="page-notes">
          <summary>
            <span>版本说明与引用</span>
            <span class="page-notes__hint">展开查看</span>
          </summary>
          <div class="page-notes__body">
            <p>
              公开简化版边界经过简化，适合浏览与一般制图，不是原始高精度包；本地研究批次仅供本地研究，不代表已公开发布或授权再分发。
            </p>
            <p>
              引用与许可以原站及 Zenodo 存档为准；1949 年为名义快照，详见
              <a href="/guide/#early-data">早期数据说明</a>。也可<a href="/guide/">阅读完整资料与使用说明</a>。
            </p>
          </div>
        </details>
      </footer>
    </template>

    <span class="sr-only" role="status" aria-live="polite">{{ statusMessage }}</span>
  </div>
</template>

<style scoped>

.downloads {
  max-width: 1120px;
  margin: 0 auto;
  padding: clamp(30px, 3.8vw, 48px) 32px 76px;
  color: var(--ink, #142f40);
}

.page-head {
  padding-bottom: 24px;
  border-bottom: 1px solid var(--line, #e3ded2);
}

.page-head h1 {
  margin: 0;
  font-family: var(--font-serif);
  font-size: clamp(32px, 4vw, 46px);
  font-weight: 600;
  line-height: 1.16;
  letter-spacing: -0.015em;
}

.lede {
  margin-top: 12px;
  font-size: 15.5px;
  line-height: 1.75;
  color: var(--ink-soft, #3c5766);
}

.state {
  margin-top: 28px;
  padding: 24px 26px;
  border: 1px dashed var(--line-strong, #cfc7b6);
  background: rgba(255, 255, 255, 0.42);
  font-size: 14px;
  color: var(--ink, #3c5766);
}

.state--error {
  border-color: #b4544b;
  border-style: solid;
  background: rgba(180, 84, 75, 0.045);
}

.state--error p {
  margin-bottom: 16px;
}

.selection {
  display: grid;
  grid-template-columns: minmax(220px, 0.9fr) minmax(230px, 0.8fr) minmax(290px, 1.15fr);
  margin-top: 24px;
  border: 1px solid var(--line-strong, #cfc7b6);
  background: linear-gradient(180deg, #ffffff 0%, #fdfcf8 100%);
  box-shadow: 0 1px 2px rgba(20, 47, 64, 0.04), 0 18px 42px rgba(20, 47, 64, 0.055);
}

.selection > * {
  padding: 22px 24px;
}

.selection__year,
.selection__facts {
  border-right: 1px solid var(--line, #e3ded2);
}

.selection__year {
  display: flex;
  flex-direction: column;
  justify-content: center;
}

.field-label {
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.14em;
  color: var(--ink-muted, #6b7f8a);
}

.quick-year {
  align-self: stretch;
  width: 100%;
  margin-top: 6px;
  padding: 8px 32px 8px 10px;
  border: 1px solid var(--line-strong, #cfc7b6);
  border-radius: var(--radius-control);
  background: #fff;
  color: var(--ink, #142f40);
  font: inherit;
  font-size: 14px;
  cursor: pointer;
}

.quick-year:focus-visible {
  outline: 2px solid var(--teal);
  outline-offset: 2px;
}

.selection__number {
  margin-top: 10px;
  font-family: var(--font-serif);
  font-size: clamp(56px, 5.8vw, 76px);
  font-weight: 600;
  line-height: 0.92;
  letter-spacing: -0.035em;
  font-variant-numeric: tabular-nums;
}

.selection__number span {
  margin-left: 8px;
  font-family: var(--font-sans);
  font-size: 16px;
  font-weight: 500;
  letter-spacing: 0.12em;
  color: var(--ink-muted, #6b7f8a);
}

.selection__batch {
  margin-top: 8px;
  font-size: 12px;
  line-height: 1.5;
  color: var(--ink-muted, #6b7f8a);
}


.panel-label {
  margin: 0 0 10px;
  font-size: 10px;
  font-weight: 600;
  letter-spacing: 0.16em;
  line-height: 1.5;
  color: var(--ink-muted, #6b7f8a);
}

.facts {
  display: grid;
  gap: 12px;
  margin: 0;
}

.fact {
  display: grid;
  grid-template-columns: 44px minmax(0, 1fr);
  column-gap: 10px;
  align-items: baseline;
  padding-bottom: 11px;
  border-bottom: 1px dotted var(--line, #e3ded2);
}

.fact:last-child {
  padding-bottom: 0;
  border-bottom: 0;
}

.fact dt {
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.06em;
  line-height: 1.8;
  color: var(--ink-muted, #6b7f8a);
}

.fact dd {
  margin: 0;
  font-family: var(--font-serif);
  font-size: 18px;
  font-weight: 600;
  line-height: 1.25;
  font-variant-numeric: tabular-nums;
}

.selection__actions {
  display: flex;
  flex-direction: column;
  justify-content: center;
  gap: 10px;
  background: linear-gradient(180deg, rgba(8, 127, 120, 0.06), rgba(8, 127, 120, 0.02));
}

.selection__actions :deep(.batch-trigger) {
  width: 100%;
  padding: 10px 14px;
  border: 1px solid var(--teal-deep, #05635e);
  border-radius: var(--radius-control);
  background: #ffffff;
  color: var(--teal-deep, #05635e);
  font-size: 13px;
  font-weight: 600;
  line-height: 1.45;
  cursor: pointer;
  transition: background-color 0.18s ease;
}

.selection__actions :deep(.batch-trigger:hover) {
  background: rgba(8, 127, 120, 0.07);
}


.button {
  display: block;
  padding: 10px 14px;
  border: 1px solid var(--ink, #142f40);
  border-radius: var(--radius-control);
  background: transparent;
  color: var(--ink, #142f40);
  font-family: var(--font-sans);
  font-size: 13px;
  font-weight: 600;
  line-height: 1.45;
  text-align: center;
  text-decoration: none;
  cursor: pointer;
  transition: background-color 0.18s ease, border-color 0.18s ease, color 0.18s ease, box-shadow 0.18s ease;
}

.button:hover {
  background: rgba(20, 47, 64, 0.055);
  color: var(--ink, #142f40);
}

.button--primary {
  border-color: var(--teal-deep, #05635e);
  background: var(--teal-deep, #05635e);
  color: #ffffff;
}

.button--primary:hover {
  border-color: var(--ink, #142f40);
  background: var(--ink, #142f40);
  color: #ffffff;
}

.download-cta {
  display: flex;
  flex-direction: column;
  justify-content: center;
  align-items: center;
  gap: 2px;
  min-height: 68px;
  padding: 12px 16px;
  border-width: 2px;
  border-radius: var(--radius-control);
  box-shadow: 0 8px 20px rgba(5, 99, 94, 0.2);
}

.button--primary.download-cta:hover {
  box-shadow: 0 10px 24px rgba(20, 47, 64, 0.22);
}

.download-cta__title {
  font-size: 16px;
  font-weight: 700;
  line-height: 1.35;
  letter-spacing: 0.01em;
}

.download-cta__meta {
  font-size: 10.5px;
  font-weight: 500;
  line-height: 1.4;
  opacity: 0.9;
}

.button--quiet {
  display: inline-block;
  padding: 7px 14px;
}

.text-link {
  align-self: center;
  font-size: 12px;
  font-weight: 600;
  line-height: 1.5;
  color: var(--teal-deep, #05635e);
}

.text-link:hover {
  color: var(--teal, #087f78);
  text-decoration: underline;
}


.browse {
  margin-top: 40px;
}

.section-head {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px 24px;
  padding-bottom: 12px;
  border-bottom: 1px solid var(--line, #e3ded2);
}

.section-head h2 {
  margin: 0;
  font-family: var(--font-serif);
  font-size: clamp(24px, 2.4vw, 29px);
  font-weight: 600;
  line-height: 1.25;
}

.section-meta {
  margin: 0;
  font-size: 12px;
  color: var(--ink-muted, #6b7f8a);
  font-variant-numeric: tabular-nums;
}

.segments {
  display: flex;
  flex-wrap: wrap;
  gap: 7px;
  margin-top: 14px;
}

.segment {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  padding: 7px 12px;
  border: 1px solid var(--line-strong, #cfc7b6);
  border-radius: var(--radius-pill);
  background: transparent;
  color: var(--ink-soft, #3c5766);
  font-family: var(--font-sans);
  font-size: 12.5px;
  line-height: 1.4;
  cursor: pointer;
  transition: background-color 0.18s ease, border-color 0.18s ease, color 0.18s ease;
}

.segment:hover {
  border-color: var(--teal, #087f78);
  color: var(--ink, #142f40);
}

.segment--active {
  border-color: var(--ink, #142f40);
  background: var(--ink, #142f40);
  color: #ffffff;
}

.segment--active:hover {
  color: #ffffff;
}

.segment__count {
  font-family: var(--font-mono);
  font-size: 10.5px;
  opacity: 0.62;
}

.year-list {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(285px, 1fr));
  gap: 8px;
  margin: 12px 0 0;
  padding: 0;
  list-style: none;
}


.year-card {
  display: flex;
  align-items: stretch;
  min-width: 0;
  border: 1px solid var(--line, #e3ded2);
  border-radius: var(--radius-card);
  background: rgba(255, 255, 255, 0.55);
  transition: border-color 0.18s ease, background-color 0.18s ease, box-shadow 0.18s ease;
}

.year-card:hover {
  border-color: var(--line-strong, #cfc7b6);
  background: #ffffff;
}

.year-card--active {
  border-color: var(--teal, #087f78);
  background: #ffffff;
  box-shadow: inset 3px 0 0 var(--teal, #087f78);
}

.year-card__select {
  flex: 1;
  display: grid;
  grid-template-columns: auto minmax(0, 1fr);
  align-items: center;
  gap: 0 12px;
  min-width: 0;
  padding: 10px 12px;
  border: 0;
  background: transparent;
  color: var(--ink, #142f40);
  font-family: var(--font-sans);
  text-align: left;
  cursor: pointer;
}

.year-card__year {
  font-family: var(--font-serif);
  font-size: 23px;
  font-weight: 600;
  line-height: 1.15;
  letter-spacing: -0.01em;
  font-variant-numeric: tabular-nums;
}

.year-card__meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 7px;
  min-width: 0;
  font-size: 11.5px;
  line-height: 1.45;
  color: var(--ink-soft, #3c5766);
  font-variant-numeric: tabular-nums;
}

.year-card__current {
  padding: 0 5px;
  border: 1px solid var(--teal, #087f78);
  border-radius: var(--radius-pill);
  font-size: 9.5px;
  line-height: 1.5;
  letter-spacing: 0.08em;
  color: var(--teal-deep, #05635e);
}


.year-card__download {
  display: inline-flex;
  align-items: center;
  padding: 0 12px;
  border-left: 1px solid var(--line, #e3ded2);
  background: rgba(8, 127, 120, 0.035);
  font-size: 11.5px;
  font-weight: 600;
  letter-spacing: 0.06em;
  color: var(--teal-deep, #05635e);
  white-space: nowrap;
}

.year-card__download:hover {
  background: rgba(8, 127, 120, 0.1);
  color: var(--teal-deep, #05635e);
}

.year-card--active .year-card__download {
  border-left-color: var(--teal-deep, #05635e);
  background: var(--teal-deep, #05635e);
  color: #ffffff;
}

.year-card--active .year-card__download:hover {
  border-left-color: var(--ink, #142f40);
  background: var(--ink, #142f40);
  color: #ffffff;
}

.dot {
  width: 3px;
  height: 3px;
  border-radius: 50%;
  background: var(--line-strong, #cfc7b6);
  flex-shrink: 0;
}


.page-foot {
  margin-top: 40px;
  padding-top: 14px;
  border-top: 1px solid var(--line, #e3ded2);
  font-size: 12px;
  line-height: 1.75;
  color: var(--ink-muted, #6b7f8a);
}

.page-notes summary {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  max-width: 100%;
  font-size: 12.5px;
  font-weight: 600;
  line-height: 1.5;
  color: var(--ink-soft, #3c5766);
  cursor: pointer;
  list-style: none;
}

.page-notes summary::-webkit-details-marker {
  display: none;
}

.page-notes summary::before {
  content: "+";
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 18px;
  height: 18px;
  flex-shrink: 0;
  border: 1px solid var(--line-strong, #cfc7b6);
  border-radius: var(--radius-xs);
  font-family: var(--font-mono);
  font-size: 12px;
  line-height: 1;
  color: var(--teal-deep, #05635e);
  background: rgba(255, 255, 255, 0.65);
}

.page-notes[open] summary {
  color: var(--teal-deep, #05635e);
}

.page-notes[open] summary::before {
  content: "−";
}

.page-notes__hint {
  font-size: 11px;
  font-weight: 400;
  color: var(--ink-muted, #6b7f8a);
}

.page-notes[open] .page-notes__hint {
  display: none;
}

.page-notes__body {
  margin-top: 10px;
  padding: 11px 14px;
  border-left: 2px solid var(--line-strong, #cfc7b6);
  background: rgba(255, 255, 255, 0.42);
}

.page-notes__body p {
  margin: 0;
}

.page-notes__body p + p {
  margin-top: 4px;
}

.page-notes__body a {
  font-weight: 600;
  color: var(--teal-deep, #05635e);
}

.sr-only {
  position: absolute;
  width: 1px;
  height: 1px;
  padding: 0;
  margin: -1px;
  overflow: hidden;
  clip: rect(0 0 0 0);
  white-space: nowrap;
  border: 0;
}


@media (max-width: 960px) {
  .selection {
    grid-template-columns: minmax(200px, 0.9fr) minmax(0, 1.1fr);
  }

  .selection__facts {
    border-right: 0;
  }

  .selection__actions {
    grid-column: 1 / -1;
    display: grid;
    grid-template-columns: minmax(240px, 1.1fr) minmax(0, 0.9fr);
    align-items: center;
    gap: 10px 16px;
    border-top: 1px solid var(--line, #e3ded2);
  }

  .selection__actions .download-cta {
    grid-column: 1;
    grid-row: 1 / span 2;
  }

  .selection__actions :deep(.batch-trigger) {
    grid-column: 2;
    grid-row: 1;
  }

  .selection__actions .text-link {
    grid-column: 2;
    grid-row: 2;
    justify-self: center;
  }
}

@media (max-width: 820px) {
  .selection {
    grid-template-columns: 1fr;
  }

  .selection__year,
  .selection__facts {
    border-right: 0;
    border-bottom: 1px solid var(--line, #e3ded2);
  }

  .selection__actions {
    display: flex;
    flex-direction: column;
    align-items: stretch;
  }

  .selection__actions .download-cta,
  .selection__actions :deep(.batch-trigger) {
    grid-column: auto;
    grid-row: auto;
    width: 100%;
  }

  .selection__actions .text-link {
    align-self: center;
  }

  .year-list {
    grid-template-columns: 1fr;
  }
}

@media (max-width: 720px) {
  .downloads {
    padding: 26px 20px 60px;
  }

  .page-head {
    padding-bottom: 20px;
  }

  .lede {
    font-size: 14.5px;
  }

  .selection > * {
    padding: 18px;
  }

  .selection__number {
    font-size: 62px;
  }

  .section-head {
    align-items: start;
  }

  .page-notes__body {
    padding: 10px 12px;
  }

  .download-cta__title {
    font-size: 15px;
  }
}

@media (prefers-reduced-motion: reduce) {
  .button,
  .segment,
  .year-card,
  .selection__actions :deep(.batch-trigger) {
    transition: none;
  }
}

</style>
