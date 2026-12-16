<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'
import BatchDownload from '../components/BatchDownload.vue'

/*
 * 数据下载页。
 * 文件清单只读取 GET /api/files：
 *   { files: [{ year, bytes, version, url, revision? }] }
 * url 指向 /api/download?year=YYYY，不在此处拼装静态下载地址。
 * revision=neilingding-island 表示内伶仃岛归属修正；
 * version=public-simplified 表示公开简化版。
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
const activeSegment = ref('')
const statusMessage = ref('')

let requestId = 0

function normalizeFile(raw) {
  const year = Number(raw && raw.year)
  if (!Number.isInteger(year)) return null
  const rawBytes = raw && raw.bytes
  const bytes = rawBytes === null || rawBytes === undefined || rawBytes === '' ? null : Number(rawBytes)
  const rawRevision = raw && raw.revision
  return {
    year,
    bytes: Number.isFinite(bytes) ? bytes : null,
    version: raw && raw.version !== null && raw.version !== undefined ? String(raw.version).trim() : '',
    revision: rawRevision !== null && rawRevision !== undefined ? String(rawRevision).trim() : '',
    url: raw && raw.url ? String(raw.url) : `/api/download?year=${year}`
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
    result.push({
      key: def.key,
      label: first === last ? String(first) : `${first}–${last}`,
      years,
      count: years.length
    })
    years.forEach((file) => knownYears.add(file.year))
  }

  const rest = sortedFiles.value.filter((file) => !knownYears.has(file.year))
  if (rest.length) {
    result.push({
      key: 'other',
      label: `${rest[0].year}–${rest[rest.length - 1].year}`,
      years: rest,
      count: rest.length
    })
  }

  return result
})

const currentSegment = computed(() => {
  return (
    segments.value.find((segment) => segment.key === activeSegment.value) ||
    segments.value[0] || { key: '', label: '', years: [], count: 0 }
  )
})

const visibleYears = computed(() => [...currentSegment.value.years].reverse())

const selectedFile = computed(() => {
  return sortedFiles.value.find((file) => file.year === selectedYear.value) || null
})

const totalBytes = computed(() => {
  return sortedFiles.value.reduce((sum, file) => {
    return sum + (file.bytes === null ? 0 : file.bytes)
  }, 0)
})

function tierName(year) {
  return year >= 1995 && year <= 1999 ? 'R2' : 'R1'
}

function tierNote(year) {
  return year >= 1995 && year <= 1999 ? '1995–1999 修正批次' : '常规年度批次'
}

function isPublicSimplified(file) {
  return Boolean(file && file.version === 'public-simplified')
}

function revisionLabel(file) {
  return file && file.revision === 'neilingding-island' ? '内伶仃岛归属修正' : ''
}

function optionLabel(file) {
  const rev = revisionLabel(file)
  return rev ? `${file.year} 年 · ${rev}` : `${file.year} 年`
}

function displayVersion(file) {
  if (!file) return '—'
  if (isPublicSimplified(file)) return '公开简化版'
  return file.version || tierName(file.year)
}

function batchNote(file) {
  if (!file) return ''
  if (isPublicSimplified(file)) return '公开简化版 · 边界经过简化'
  return tierNote(file.year)
}

const scopeKind = computed(() => {
  if (!sortedFiles.value.length) return 'empty'
  const publicCount = sortedFiles.value.filter((file) => isPublicSimplified(file)).length
  if (publicCount === sortedFiles.value.length) return 'public'
  if (publicCount > 0) return 'mixed'
  return 'local'
})

const headerKicker = computed(() => {
  if (loading.value) return 'DATA · 年度数据'
  if (scopeKind.value === 'public') return 'DATA · 公开简化版'
  if (scopeKind.value === 'local') return 'DATA · 本机研究镜像'
  return 'DATA · 年度数据'
})

const scopeNote = computed(() => {
  if (loading.value) {
    return {
      label: '使用范围',
      summary: '正在确认可用版本与使用范围。',
      text: '正在确认可用版本与使用范围；公开简化版与本地研究批次的说明见资料页。'
    }
  }
  if (scopeKind.value === 'public') {
    return {
      label: '公开简化版',
      summary: '边界经过简化，适合浏览与一般制图，不是原始高精度包。',
      text: '边界经过简化，适合浏览与一般制图，不是原始高精度包，也不是本地私有研究镜像。引用与许可以原站和 Zenodo 存档为准。'
    }
  }
  if (scopeKind.value === 'mixed') {
    return {
      label: '版本说明',
      summary: '清单包含公开简化版与本地批次，请按版本标识选择。',
      text: '清单包含公开简化版与本地批次：公开简化版不是原始高精度包或本地私有文件；本地批次仅限本地研究，不代表已公开发布。'
    }
  }
  if (scopeKind.value === 'empty') {
    return {
      label: '使用范围',
      summary: '暂未提供年度文件。',
      text: '暂未提供年度文件。数据使用范围与许可请以资料说明和原站存档为准。'
    }
  }
  return {
    label: '使用范围',
    summary: '仅限本地研究使用，不表示已公开发布或授权再分发。',
    text: '仅限本地研究使用。本页不表示数据已经公开发布，也不授予再分发或再许可。'
  }
})

const yearChangesHref = computed(() => {
  return selectedFile.value ? `/changes/?year=${selectedFile.value.year}` : '/changes/'
})

const hasRevisedFiles = computed(() => sortedFiles.value.some((file) => revisionLabel(file)))

const footerSource = computed(() => {
  if (scopeKind.value === 'public') {
    return '公开简化版边界经过简化，不适合高精度空间分析；引用与许可以原站与 Zenodo 存档为准。'
  }
  if (scopeKind.value === 'mixed') {
    return '请按各文件版本与修订标识使用；本地批次不代表已公开发布，公开简化版不是原始高精度包。'
  }
  return '数据仅限本地研究，不代表已公开发布。'
})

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

function exactBytes(bytes) {
  if (bytes === null || bytes === undefined || !Number.isFinite(Number(bytes))) return '未提供字节数'
  return `${new Intl.NumberFormat('zh-CN').format(Math.round(Number(bytes)))} 字节`
}

function downloadUrl(file) {
  return file && file.url ? file.url : `/api/download?year=${file ? file.year : ''}`
}

function updateUrl(year) {
  const url = new URL(window.location.href)
  url.searchParams.set('year', String(year))
  window.history.replaceState(null, '', url)
}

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
  statusMessage.value = `当前选年 ${file.year} 年，版本 ${displayVersion(file)}${revisionLabel(file) ? '，' + revisionLabel(file) : ''}，文件体积 ${formatSize(file.bytes)}。`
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
  if (requested !== null && files.value.some((file) => file.year === requested)) {
    selectYear(requested, { updateUrl: false })
  }
}

onMounted(() => {
  loadFiles()
  window.addEventListener('popstate', syncFromUrl)
})

onUnmounted(() => {
  requestId += 1
  window.removeEventListener('popstate', syncFromUrl)
})
</script>

<template>
  <div class="downloads">
    <header class="page-head">
      <div class="page-head__main">
        <p class="kicker">{{ headerKicker }}</p>
        <h1>下载年度行政区划数据</h1>
        <p class="lede">
          选年即可一键下载 CTAmap 年度三层 GeoPackage；下载前核对文件体积、版本与修订信息。
        </p>
      </div>
      <aside class="scope-note" aria-label="使用范围说明">
        <p class="scope-note__label">{{ scopeNote.label }}</p>
        <p>{{ scopeNote.summary }}</p>
        <a href="/guide/">阅读资料与使用说明</a>
      </aside>
    </header>

    <p v-if="loading" class="state" role="status">正在读取文件清单…</p>

    <div v-else-if="error" class="state state--error" role="alert">
      <p>{{ error }}</p>
      <button type="button" class="button button--quiet" @click="loadFiles">重新读取</button>
    </div>

    <p v-else-if="!sortedFiles.length" class="state" role="status">
      暂未提供可下载的年度文件，请稍后重试或查看资料说明。
    </p>

    <template v-else>
      <section v-if="selectedFile" class="selection" aria-labelledby="selection-title">
        <div class="selection__year">
          <label for="quick-year" id="selection-title" class="kicker">选择年份</label>
          <select id="quick-year" class="quick-year" :value="selectedYear" @change="selectYear($event.target.value)">
            <option v-for="file in [...sortedFiles].reverse()" :key="file.year" :value="file.year">{{ optionLabel(file) }}</option>
          </select>
          <p class="selection__number">{{ selectedFile.year }}<span>年</span></p>
          <p class="selection__name">
            {{ isPublicSimplified(selectedFile) ? '年度三层 GeoPackage · 公开简化版' : '年度三层 GeoPackage' }}
          </p>
          <p class="selection__batch">
            <span class="badge">{{ displayVersion(selectedFile) }}</span>
            {{ batchNote(selectedFile) }}
          </p>
          <p v-if="revisionLabel(selectedFile)" class="selection__revision">
            <span class="badge badge--revision">修订</span>
            {{ revisionLabel(selectedFile) }}
          </p>
        </div>

        <div class="selection__facts">
          <p class="panel-label">下载前核对</p>
          <dl class="facts" aria-label="当前年度的文件校验信息">
            <div class="fact">
              <dt>文件体积</dt>
              <dd>{{ formatSize(selectedFile.bytes) }}</dd>
              <p>{{ exactBytes(selectedFile.bytes) }}</p>
            </div>
            <div class="fact">
              <dt>版本 / 批次</dt>
              <dd>{{ displayVersion(selectedFile) }}</dd>
              <p>{{ isPublicSimplified(selectedFile) ? '边界经过简化 · 省 / 市 / 县三层' : '省 / 市 / 县三层' }}</p>
            </div>
            <div class="fact">
              <dt>坐标参考</dt>
              <dd>WGS 84</dd>
              <p>EPSG:4326</p>
            </div>
          </dl>
        </div>

        <div class="selection__actions">
          <p class="panel-label">选年即下</p>
          <a
            class="button button--primary download-cta"
            :href="downloadUrl(selectedFile)"
          >
            <span class="download-cta__title">一键下载 {{ selectedFile.year }} 年数据</span>
            <span class="download-cta__meta">{{ displayVersion(selectedFile) }} · {{ formatSize(selectedFile.bytes) }} · 三层 GeoPackage</span>
          </a>
          <a class="button button--atlas" :href="`/atlas/?year=${selectedFile.year}`">进入 {{ selectedFile.year }} 年地图集</a>
          <div class="selection__links">
            <a class="text-link" :href="`/years/${selectedFile.year}/`">查看年度资料详情 →</a>
            <a
              class="changes-link"
              :href="yearChangesHref"
              :aria-label="`查看 ${selectedFile.year} 年区划变更`"
            >该年区划变更 →</a>
          </div>
        </div>
      </section>

      <section class="browse" aria-labelledby="browse-title">
        <div class="section-head">
          <div>
            <p class="kicker">年份分段浏览</p>
            <h2 id="browse-title">按年份选择</h2>
          </div>
          <div class="browse-actions">
            <p class="section-meta">共 {{ sortedFiles.length }} 个年度 · 合计 {{ formatSize(totalBytes) }}</p>
            <BatchDownload :year="selectedYear" />
          </div>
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
              :title="`${file.year} 年 · ${formatSize(file.bytes)} · ${displayVersion(file)}${revisionLabel(file) ? ' · ' + revisionLabel(file) : ''} · ${exactBytes(file.bytes)}`"
              @click="selectYear(file.year)"
            >
              <span class="year-card__year">{{ file.year }}</span>
              <span class="year-card__meta">
                <span>{{ formatSize(file.bytes) }}</span>
                <span class="dot" aria-hidden="true"></span>
                <span>{{ displayVersion(file) }}</span>
                <span v-if="revisionLabel(file)" class="year-card__revision">{{ revisionLabel(file) }}</span>
                <span v-if="selectedYear === file.year" class="year-card__current">当前</span>
              </span>
              <span class="year-card__bytes">{{ exactBytes(file.bytes) }}</span>
            </button>
            <a
              class="year-card__download"
              :href="downloadUrl(file)"
              :aria-label="`下载 ${file.year} 年 GeoPackage`"
            >下载</a>
          </li>
        </ul>
      </section>

      <footer class="page-foot">
        <details class="page-notes">
          <summary>
            <span>使用范围、批次与早期数据说明</span>
            <span class="page-notes__hint">展开查看</span>
          </summary>
          <div class="page-notes__body">
            <p>
              <strong>{{ scopeNote.label }}：</strong>{{ scopeNote.text }}
            </p>
            <p v-if="hasRevisedFiles">
              标注“内伶仃岛归属修正”的年度已包含该岛归属修正；下载前请核对年份、版本与修订标识。
            </p>
            <p v-if="scopeKind === 'local'">
              1995–1999 年度使用 R2 修正批次，其余年度使用 R1；R1 / R2 是本地整理批次标识，不是公开版本号。
            </p>
            <p v-else-if="scopeKind === 'public'">
              当前为公开简化版，边界经过简化，不是原始高精度包；如需高精度研究数据，请核对原站与 Zenodo 的完整版本。
            </p>
            <p v-else>
              清单包含公开简化版与本地批次，请按各文件的版本与修订标识使用。
            </p>
            <p>
              1949 年初为名义快照，早期原生县面不可直接用作位置图层，详见
              <a href="/guide/#early-data">早期数据说明</a>。
            </p>
            <p class="page-foot__source">{{ footerSource }}</p>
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

.kicker {
  margin: 0;
  font-family: var(--font-sans, sans-serif);
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.22em;
  line-height: 1.5;
  text-transform: uppercase;
  color: var(--teal, #087f78);
}

.page-head {
  display: grid;
  grid-template-columns: minmax(0, 1.7fr) minmax(260px, 0.78fr);
  gap: 36px;
  align-items: center;
  padding-bottom: 24px;
  border-bottom: 1px solid var(--line, #e3ded2);
}

.page-head h1 {
  margin: 10px 0 0;
  font-family: var(--font-serif, Georgia, serif);
  font-size: clamp(32px, 4vw, 48px);
  font-weight: 600;
  line-height: 1.16;
  letter-spacing: -0.015em;
}

.lede {
  max-width: 43em;
  margin-top: 12px;
  font-size: 15.5px;
  line-height: 1.75;
  color: var(--ink-soft, #3c5766);
}

.scope-note {
  padding: 4px 0 4px 16px;
  border-left: 2px solid var(--teal, #087f78);
  font-size: 12.5px;
  line-height: 1.65;
  color: var(--ink-soft, #3c5766);
}

.scope-note__label {
  margin-bottom: 3px;
  font-size: 10.5px;
  font-weight: 600;
  letter-spacing: 0.18em;
  color: var(--ink-muted, #6b7f8a);
}

.scope-note a {
  display: inline-block;
  margin-top: 6px;
  font-weight: 600;
  color: var(--teal-deep, #05635e);
}

.state {
  margin-top: 28px;
  padding: 24px 26px;
  border: 1px dashed var(--line-strong, #cfc7b6);
  background: rgba(255, 255, 255, 0.42);
  font-size: 14px;
  color: var(--ink-soft, #3c5766);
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
  grid-template-columns: minmax(230px, 0.92fr) minmax(270px, 1.02fr) minmax(290px, 1.08fr);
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

.quick-year {
  align-self: stretch;
  width: 100%;
  margin-top: 6px;
  padding: 8px 32px 8px 10px;
  border: 1px solid var(--line-strong, #cfc7b6);
  border-radius: 4px;
  background: #fff;
  color: var(--ink, #142f40);
  font: inherit;
  font-size: 14px;
  cursor: pointer;
}

.quick-year:focus-visible {
  outline: 2px solid var(--teal, #087f78);
  outline-offset: 3px;
}

.selection__number {
  margin-top: 10px;
  font-family: var(--font-serif, Georgia, serif);
  font-size: clamp(56px, 5.8vw, 76px);
  font-weight: 600;
  line-height: 0.92;
  letter-spacing: -0.035em;
  font-variant-numeric: tabular-nums;
}

.selection__number span {
  margin-left: 8px;
  font-family: var(--font-sans, sans-serif);
  font-size: 16px;
  font-weight: 500;
  letter-spacing: 0.12em;
  color: var(--ink-muted, #6b7f8a);
}

.selection__name {
  margin-top: 10px;
  font-size: 13.5px;
  letter-spacing: 0.03em;
  color: var(--ink-soft, #3c5766);
}

.selection__batch {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-top: 8px;
  font-size: 12px;
  color: var(--ink-muted, #6b7f8a);
}

.selection__revision {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-top: 6px;
  font-size: 12px;
  color: var(--ink-soft, #3c5766);
}

.badge {
  display: inline-block;
  padding: 1px 7px;
  border: 1px solid var(--teal, #087f78);
  border-radius: 2px;
  font-family: var(--font-mono, monospace);
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.06em;
  color: var(--teal-deep, #05635e);
  background: rgba(8, 127, 120, 0.05);
}

.badge--revision {
  border-color: #b07a3c;
  color: #7a5124;
  background: rgba(176, 122, 60, 0.08);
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
  gap: 10px;
  margin: 0;
}

.fact {
  display: grid;
  grid-template-columns: 68px minmax(0, 1fr);
  column-gap: 10px;
  align-items: baseline;
  padding-bottom: 9px;
  border-bottom: 1px dotted var(--line, #e3ded2);
}

.fact:last-child {
  padding-bottom: 0;
  border-bottom: 0;
}

.fact dt {
  grid-column: 1;
  grid-row: 1 / span 2;
  font-size: 10.5px;
  font-weight: 600;
  letter-spacing: 0.08em;
  line-height: 1.8;
  color: var(--ink-muted, #6b7f8a);
}

.fact dd {
  grid-column: 2;
  margin: 0;
  font-family: var(--font-serif, Georgia, serif);
  font-size: 18px;
  font-weight: 600;
  line-height: 1.25;
  font-variant-numeric: tabular-nums;
}

.fact p {
  grid-column: 2;
  margin-top: 1px;
  font-size: 11px;
  line-height: 1.45;
  color: var(--ink-muted, #6b7f8a);
  font-variant-numeric: tabular-nums;
}

.selection__actions {
  display: flex;
  flex-direction: column;
  justify-content: center;
  gap: 9px;
  background: linear-gradient(180deg, rgba(8, 127, 120, 0.06), rgba(8, 127, 120, 0.02));
}

.selection__actions .panel-label {
  margin-bottom: 0;
}

.button {
  display: block;
  padding: 10px 14px;
  border: 1px solid var(--ink, #142f40);
  border-radius: 4px;
  background: transparent;
  color: var(--ink, #142f40);
  font-family: var(--font-sans, sans-serif);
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
  min-height: 64px;
  padding: 11px 16px;
  border-width: 2px;
  border-radius: 5px;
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

.button--atlas {
  padding: 9px 12px;
  border-color: var(--line-strong, #cfc7b6);
  background: rgba(255, 255, 255, 0.72);
  font-size: 12.5px;
}

.button--atlas:hover {
  border-color: var(--teal, #087f78);
  background: #ffffff;
}

.button--quiet {
  display: inline-block;
  padding: 7px 14px;
}

.selection__links {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: 6px 12px;
  padding-top: 2px;
}

.text-link,
.changes-link {
  font-size: 12px;
  font-weight: 600;
  line-height: 1.5;
  white-space: nowrap;
  color: var(--teal-deep, #05635e);
}

.text-link:hover,
.changes-link:hover {
  color: var(--teal, #087f78);
  text-decoration: underline;
}

.micro {
  font-size: 10.5px;
  line-height: 1.5;
  text-align: center;
  color: var(--ink-muted, #6b7f8a);
  overflow-wrap: anywhere;
}

.micro code,
.page-foot code {
  font-family: var(--font-mono, monospace);
  font-size: 0.94em;
  color: var(--ink-soft, #3c5766);
}

.browse {
  margin-top: 38px;
}

.section-head {
  display: flex;
  flex-wrap: wrap;
  align-items: end;
  justify-content: space-between;
  gap: 10px 24px;
  padding-bottom: 12px;
  border-bottom: 1px solid var(--line, #e3ded2);
}

.section-head h2 {
  margin: 4px 0 0;
  font-family: var(--font-serif, Georgia, serif);
  font-size: clamp(24px, 2.4vw, 29px);
  font-weight: 600;
  line-height: 1.25;
}

.browse-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px 18px;
}

.browse-actions :deep(.batch-trigger) {
  border: 1px solid var(--teal-deep, #05635e);
  border-radius: 4px;
  padding: 9px 14px;
  background: #ffffff;
  color: var(--teal-deep, #05635e);
  font-size: 13px;
  font-weight: 600;
}

.browse-actions :deep(.batch-trigger:hover) {
  background: rgba(8, 127, 120, 0.07);
}

.section-meta {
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
  border-radius: 999px;
  background: transparent;
  color: var(--ink-soft, #3c5766);
  font-family: var(--font-sans, sans-serif);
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
  font-family: var(--font-mono, monospace);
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
  border-radius: 4px;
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
  grid-template-rows: auto auto;
  column-gap: 12px;
  align-items: baseline;
  min-width: 0;
  padding: 10px 12px;
  border: 0;
  background: transparent;
  color: var(--ink, #142f40);
  font-family: var(--font-sans, sans-serif);
  text-align: left;
  cursor: pointer;
}

.year-card__year {
  grid-row: 1 / span 2;
  font-family: var(--font-serif, Georgia, serif);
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

.year-card__revision {
  padding: 0 5px;
  border: 1px solid #b07a3c;
  border-radius: 2px;
  background: rgba(176, 122, 60, 0.07);
  font-size: 9.5px;
  line-height: 1.5;
  letter-spacing: 0.04em;
  color: #7a5124;
  white-space: nowrap;
}

.year-card__current {
  padding: 0 5px;
  border: 1px solid var(--teal, #087f78);
  border-radius: 2px;
  font-size: 9.5px;
  line-height: 1.5;
  letter-spacing: 0.08em;
  color: var(--teal-deep, #05635e);
}

.year-card__bytes {
  margin-top: 2px;
  font-size: 10px;
  line-height: 1.45;
  color: var(--ink-muted, #6b7f8a);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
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
  margin-top: 38px;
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
  border-radius: 3px;
  font-family: var(--font-mono, monospace);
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

.page-foot p + p {
  margin-top: 4px;
}

.page-foot strong {
  font-weight: 600;
  color: var(--ink-soft, #3c5766);
}

.page-foot__source {
  margin-top: 8px !important;
  padding-top: 8px;
  border-top: 1px dotted var(--line-strong, #cfc7b6);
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
    grid-template-columns: minmax(240px, 1.15fr) minmax(0, 0.85fr);
    align-items: center;
    gap: 9px 14px;
    border-top: 1px solid var(--line, #e3ded2);
  }

  .selection__actions .panel-label {
    grid-column: 1 / -1;
  }

  .download-cta {
    grid-column: 1;
    grid-row: 2 / span 2;
    min-height: 58px;
  }

  .button--atlas {
    grid-column: 2;
    grid-row: 2;
  }

  .selection__links {
    grid-column: 2;
    grid-row: 3;
    justify-content: flex-start;
    padding-top: 0;
  }
}

@media (max-width: 820px) {
  .page-head {
    grid-template-columns: 1fr;
    gap: 20px;
    align-items: start;
  }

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
    gap: 9px;
  }

  .selection__actions .panel-label,
  .download-cta,
  .button--atlas,
  .selection__links {
    grid-column: auto;
    grid-row: auto;
  }

  .selection__links {
    justify-content: space-between;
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

  .facts {
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 8px;
  }

  .fact {
    display: block;
    padding: 0 9px 0 0;
    border-bottom: 0;
  }

  .fact:not(:last-child) {
    border-right: 1px dotted var(--line, #e3ded2);
  }

  .fact:last-child {
    padding-right: 0;
  }

  .fact dt {
    display: block;
    line-height: 1.5;
    letter-spacing: 0.03em;
  }

  .fact dd {
    font-size: 16px;
    line-height: 1.35;
  }

  .fact p {
    margin-top: 2px;
    font-size: 9.5px;
    line-height: 1.35;
    overflow-wrap: anywhere;
  }

  .section-head {
    align-items: start;
  }

  .section-meta {
    margin-left: 0;
  }

  .page-notes__body {
    padding: 10px 12px;
  }
}

@media (prefers-reduced-motion: reduce) {
  .button,
  .segment,
  .year-card {
    transition: none;
  }
}
</style>
