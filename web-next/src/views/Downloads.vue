<script setup>
import { computed, defineAsyncComponent, onMounted, onUnmounted, ref, watch } from 'vue'
import AnnualFormat from '../components/AnnualFormat.vue'
import BatchDownload from '../components/BatchDownload.vue'
import { sanitizePublicMessage } from '../publicErrors.js'

// 年度单位分类汇总数据约 790KB；只随本页按需分块加载，不进入 Downloads 首屏 chunk。
// vm 源码测试会把 import 行剥离，这里保留无 defineAsyncComponent 时的占位回退。
const UnitCountSummary = typeof defineAsyncComponent === 'function'
  ? defineAsyncComponent(() => import('../components/UnitCountSummary.vue'))
  : { name: 'UnitCountSummary' }

const PUBLIC_VERSION_LABEL = 'CTAmap 团队修订公开版（1949–2026）'

/*
 * 数据下载页。
 * 可选下载年份只绑定 GET /api/files 的当前原生精度范围（部分发布为
 * scope.availableYears；完整旧索引则取实际返回的 files 年份），不再用地图
 * /api/years 或本地默认 78 年兜底。首屏 GET /api/files 取得总范围及元数据；
 * 单年 GET /api/files?year=YYYY 只补元数据，不覆盖总 scope。
 *   { files: [{ year, bytes, version, source, precision, url, formats, sha256? }], scope? }
 * 503 / 异常显示暂不可用与重试，不渲染假年份；不提供下载入口时不出链。
 * 行级 sha256 仅绑定当前 gpkg 对象（直输源 GPKG）；格式对象只读取
 * formats[format].sha256 / source / version / url，绝不回退复用行级 SHA。
 * 缺失或不合法 SHA 如实标注“未提供”，不根据 version/source 标签推断。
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

// 图层下载候选：对外 layer=maritime|county|prefecture|province；无 layer 保持旧整年整包语义。
const LAYER_CODES = ['maritime', 'county', 'prefecture', 'province']
const LAYER_LABELS = { maritime: '十段线', county: '县级', prefecture: '地级', province: '省级' }
const LAYER_OPTIONS = [
  { value: null, label: '整年整包' },
  { value: 'maritime', label: '十段线' },
  { value: 'county', label: '县级' },
  { value: 'prefecture', label: '地级' },
  { value: 'province', label: '省级' }
]
const INVALID_LAYER = '__invalid__'

const years = ref([])
const files = ref([])
const loading = ref(true)
const error = ref('')
const selectedYear = ref(null)
const manifestPrecision = ref('')
// 当前选年的元数据状态：idle | loading | ready | empty | error。
const selectionState = ref('idle')
const selectionError = ref('')
const requestedYearNotice = ref('')
// 显式“加载全部年份”的状态：idle | loading | ready | error（不自动重拉）。
const fullListState = ref('idle')
const fullListError = ref('')
const formatLabels = { gpkg: 'GeoPackage', shp: 'Shapefile', kml: 'KML', geojson: 'GeoJSON' }
const ALL_FORMATS = ['gpkg', 'shp', 'kml', 'geojson']
function downloadPrecisionValue(value) {
  return typeof value === 'string' && value.trim().toLowerCase() === 'native' ? 'native' : ''
}
// 只有成功读取且明确标注 native 的清单才参与原精度判定；不再渲染任何简化版。
function detectDownloadPrecision(payload, headerPrecision) {
  const rows = Array.isArray(payload && payload.files) ? payload.files : []
  if (
    downloadPrecisionValue(payload && payload.precision) === 'native' ||
    downloadPrecisionValue(headerPrecision) === 'native' ||
    rows.some((row) => downloadPrecisionValue(row && row.precision) === 'native')
  ) return 'native'
  return ''
}
function downloadPrecisionLabel(file) {
  if (!file) return '未标明'
  if (file.precision === 'native') return '原始精度'
  return '未标明'
}
function validSha256(value) {
  const text = typeof value === 'string' ? value.trim() : ''
  return /^[0-9a-f]{64}$/i.test(text) ? text.toLowerCase() : ''
}
function downloadObjectMeta(file, format = 'gpkg') {
  if (!file) return { sha256: '', source: '', version: '未标明', corrected: false, url: '' }
  const fmt = format || 'gpkg'
  const formatMeta = fmt === 'gpkg' ? null : (file.formats && file.formats[fmt]) || null
  const source = formatMeta && typeof formatMeta.source === 'string' && formatMeta.source.trim()
    ? formatMeta.source.trim()
    : (typeof file.source === 'string' ? file.source.trim() : '')
  const version = formatMeta && typeof formatMeta.version === 'string' && formatMeta.version.trim()
    ? formatMeta.version.trim()
    : (file.version || '未标明')
  const corrected = formatMeta && typeof formatMeta.corrected === 'boolean'
    ? formatMeta.corrected
    : (file.corrected === true || /-corrected$/i.test(source))
  const sha256 = fmt === 'gpkg'
    ? validSha256(file.sha256)
    : validSha256(formatMeta && formatMeta.sha256)
  const url = formatMeta && typeof formatMeta.url === 'string' && formatMeta.url
    ? formatMeta.url
    : (typeof file.url === 'string' ? file.url : '')
  return { sha256, source, version, corrected, url }
}
function sourceLabelFor(source, corrected, version) {
  const cleanSource = typeof source === 'string' ? source.trim() : ''
  const isCorrected = corrected === true || /-corrected$/i.test(cleanSource)
  return PUBLIC_VERSION_LABEL + (isCorrected ? ' · 已审核修正版' : '')
}
function downloadSourceLabel(file, format = 'gpkg') {
  if (!file) return '未标明'
  if (file.layer) {
    if (file.shared) return `${PUBLIC_VERSION_LABEL} · 现代共享参考`
    return PUBLIC_VERSION_LABEL
  }
  const meta = downloadObjectMeta(file, format)
  return sourceLabelFor(meta.source, meta.corrected, meta.version)
}
function downloadVersionLabel(file, format = 'gpkg') {
  if (!file) return '未标明'
  if (file.layer) return file.version || downloadObjectMeta(file, format).version || '未标明'
  return downloadObjectMeta(file, format).version || '未标明'
}
function downloadShaLabel(file, format = 'gpkg') {
  if (!file) return '未提供'
  const sha = downloadObjectMeta(file, format).sha256
  return sha || '未提供'
}
function buildCitation(file, format, sizeTextValue, downloadUrlValue = '') {
  if (!file) return ''
  const fmt = format || 'gpkg'
  const formatNames = { gpkg: 'GeoPackage', shp: 'Shapefile', kml: 'KML', geojson: 'GeoJSON' }
  const meta = downloadObjectMeta(file, fmt)
  const url = typeof downloadUrlValue === 'string' && downloadUrlValue ? downloadUrlValue : meta.url
  const layerName = file.layer ? (LAYER_LABELS[file.layer] || file.layer) : ''
  const parts = [
    layerName ? `CTAmap ${file.year} 年${layerName}图层数据` : `CTAmap ${file.year} 年年度行政区划数据`,
    ...(layerName ? [`图层：${layerName}`] : []),
    `公开版本：${PUBLIC_VERSION_LABEL}`,
    '项目原创部分许可：CC BY 4.0（https://creativecommons.org/licenses/by/4.0/）',
    `精度：${downloadPrecisionLabel(file)}`,
    `格式：${formatNames[fmt] || fmt || '未标明'}`,
    `大小：${sizeTextValue || '未知'}`,
    `SHA-256：${downloadShaLabel(file, fmt)}`
  ]
  if (typeof url === 'string' && url) parts.push(`下载：${url}`)
  return parts.join('；') + '。'
}
function readFormatParam() {
  const value = new URLSearchParams(window.location.search).get('format')
  return Object.hasOwn(formatLabels, value) ? value : 'gpkg'
}
const selectedFormat = ref(readFormatParam())
const formatLabel = computed(() => formatLabels[selectedFormat.value])

function readLayerParam() {
  const raw = new URLSearchParams(window.location.search).get('layer')
  if (raw === null) return null
  return LAYER_CODES.includes(raw) ? raw : INVALID_LAYER
}
// null = 旧整年整包（无 layer 链接）；合法 code = 单层；INVALID_LAYER = URL 非法图层。
const selectedLayer = ref(readLayerParam())

function selectLayer(layer) {
  const next = layer === null || LAYER_CODES.includes(layer) ? layer : null
  selectedLayer.value = next
  syncSelectedFormat()
  if (selectedYear.value !== null) updateUrl(selectedYear.value)
  statusMessage.value = next === null ? '已选择整年整包。' : `已选择「${LAYER_LABELS[next]}」图层。`
}
const activeSegment = ref('')
const statusMessage = ref('')
let catalogRequestId = 0
let selectionToken = 0
let fullListRequestId = 0
const yearInflight = new Map()
let sizeController = null
let sizeRequestId = 0
let sizePromise = null
let sizeRequestKey = ''
const FILES_TIMEOUT_MS = 15000
const HEAD_TIMEOUT_MS = 10000

// 超时中止 fetch signal，并区分超时与调用方的显式取消。
function createTimeoutAbort(timeoutMs) {
  const controller = new AbortController()
  let timedOut = false
  const timer = setTimeout(() => {
    timedOut = true
    controller.abort()
  }, timeoutMs)
  return {
    signal: controller.signal,
    timedOut: () => timedOut,
    cleanup() {
      clearTimeout(timer)
    }
  }
}

function validSize(value) {
  return Number.isSafeInteger(value) && value >= 0 ? value : null
}

function withFormatSize(meta, bytes) {
  return { ...(meta || {}), size: validSize(bytes) }
}

function fileSize(file, format = selectedFormat.value) {
  return format === 'gpkg' ? file.bytes : file.formats[format]?.size ?? null
}

function sizeText(file, format = selectedFormat.value) {
  const bytes = fileSize(file, format)
  if (bytes !== null) return formatSize(bytes)
  const state = file.sizeStates[format]
  if (state === 'loading') return '正在计算…'
  if (state === 'error') return '计算失败，可重试'
  if (format === 'gpkg') return '未提供大小'
  if (file && (file.whole || file.layer)) return '未提供'
  if (file && !legacyAvailableFormats(file).includes(format)) return '未提供'
  return file.year === selectedYear.value && format === selectedFormat.value ? '等待计算…' : '选择该年计算'
}

function calculateSelectedSize(timeoutMs = HEAD_TIMEOUT_MS) {
  // 图层模式：链接只在可信原精度元数据命中时生成，不用 HEAD 补造大小/链接；
  // 既有整年整包仍走同一 HEAD 路径（旧 URL 不变；带 layer 的行会自动带 layer）。
  if (layerMode.value) return Promise.resolve()
  const file = selectedFile.value
  const format = selectedFormat.value
  if (!file || format === 'gpkg' || fileSize(file, format) !== null) return Promise.resolve()
  // Modern whole rows must be proven by the manifest; never HEAD-probe an
  // unlisted format into existence. Legacy rows without whole keep size probing.
  if (file.whole) return Promise.resolve()
  if (!legacyAvailableFormats(file).includes(format)) return Promise.resolve()
  const tokenAtStart = selectionToken
  const layerAtStart = selectedLayer.value
  const key = `${file.year}:${format}`
  if (sizePromise) {
    if (sizeRequestKey === key) return sizePromise
    return sizePromise.then(() => {
      if (selectedFile.value === file && selectedFormat.value === format
        && selectionToken === tokenAtStart && selectedLayer.value === layerAtStart) return calculateSelectedSize()
    })
  }
  const controller = new AbortController()
  sizeController = controller
  sizeRequestKey = key
  const id = ++sizeRequestId
  let headTimedOut = false
  const headTimer = setTimeout(() => {
    if (id !== sizeRequestId) return
    headTimedOut = true
    controller.abort()
  }, timeoutMs)
  file.sizeStates[format] = 'loading'
  sizePromise = (async () => {
    try {
      const response = await fetch(downloadUrl(file, format), { method: 'HEAD', cache: 'no-store', redirect: 'error', signal: controller.signal })
      if (!response.ok) throw new Error('下载链接暂时不可用')
      // HEAD 核年/层/格式/版本（及图层绑定），拒绝跨年/错格式/旧版本响应。
      if (response.headers.get('X-CTAmap-Year') !== String(file.year)) throw new Error('响应年份与请求不一致')
      const versionHeader = response.headers.get('X-CTAmap-Version')
      if (versionHeader && file.version && file.version !== '未标明' && versionHeader !== file.version) {
        throw new Error('响应版本与请求不一致')
      }
      const layerHeader = response.headers.get('X-CTAmap-Layer')
      if (file.layer) {
        if (layerHeader !== file.layer) throw new Error('响应图层与请求不一致')
        if (response.headers.get('X-CTAmap-Format') !== format) throw new Error('响应格式与请求不一致')
        if (file.materialVersion && response.headers.get('X-CTAmap-Material-Version') !== file.materialVersion) {
          throw new Error('响应物料版本与请求不一致')
        }
        if (file.sourceSha256 && response.headers.get('X-CTAmap-Source-SHA256') !== file.sourceSha256) {
          throw new Error('响应源摘要与请求不一致')
        }
      } else if (layerHeader !== null) {
        throw new Error('整年下载响应不应包含图层标识')
      }
      const length = response.headers.get('Content-Length')
      const bytes = length !== null && /^\d+$/.test(length) ? validSize(Number(length)) : null
      if (bytes === null) throw new Error('响应缺少有效大小')
      if (id !== sizeRequestId) return
      if (selectionToken !== tokenAtStart || selectedLayer.value !== layerAtStart
        || selectedFile.value !== file || selectedFormat.value !== format) {
        delete file.sizeStates[format]
        return
      }
      file.formats[format] = withFormatSize(file.formats[format], bytes)
      delete file.sizeStates[format]
    } catch (err) {
      if (id !== sizeRequestId) return
      if (selectionToken !== tokenAtStart || selectedLayer.value !== layerAtStart
        || selectedFile.value !== file || selectedFormat.value !== format) {
        delete file.sizeStates[format]
        return
      }
      if (err.name !== 'AbortError' || headTimedOut) file.sizeStates[format] = 'error'
    } finally {
      clearTimeout(headTimer)
      if (id === sizeRequestId) {
        sizeController = null
        sizePromise = null
        sizeRequestKey = ''
      }
    }
  })()
  return sizePromise
}

watch([selectedYear, selectedFormat, files], () => calculateSelectedSize())

// 图层元数据按行规范化：只有明确 native 的元数据才标原精度；其余不认定为
// 可信原精度，绝不把旧简化数据当原精度图层。内部对象 key/path 不进入此处。
function normalizeLayerRow(raw, year, code, listingPrecision) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const rawBytes = raw.bytes
  const bytes = rawBytes === null || rawBytes === undefined || rawBytes === '' ? null : Number(rawBytes)
  const source = typeof raw.source === 'string' ? raw.source.trim() : ''
  const rawPrecision = typeof raw.precision === 'string' ? raw.precision.trim().toLowerCase() : ''
  let precision = ''
  if (listingPrecision === 'native') precision = (rawPrecision && rawPrecision !== 'native') ? '' : 'native'
  else precision = rawPrecision === 'native' ? 'native' : ''
  const version = typeof raw.version === 'string' && raw.version.trim() ? raw.version.trim() : '未标明'
  return {
    year,
    layer: code,
    bytes: validSize(bytes),
    version,
    precision,
    source,
    corrected: raw.corrected === true || /-corrected$/i.test(source),
    sha256: validSha256(raw.sha256),
    materialVersion: typeof raw.materialVersion === 'string' && raw.materialVersion.trim() ? raw.materialVersion.trim() : '',
    sourceVersion: typeof raw.sourceVersion === 'string' && raw.sourceVersion.trim() ? raw.sourceVersion.trim() : '',
    sourceSha256: validSha256(raw.sourceSha256),
    previewOnly: raw.previewOnly === true,
    previewName: typeof raw.previewName === 'string' ? raw.previewName : '',
    shared: raw.shared === true,
    temporal: typeof raw.temporal === 'string' && raw.temporal.trim() ? raw.temporal.trim() : '',
    historicalUse: typeof raw.historicalUse === 'boolean' ? raw.historicalUse : undefined,
    url: typeof raw.url === 'string' && raw.url ? raw.url : '',
    formats: Object.fromEntries(['kml', 'shp', 'geojson'].map(format => {
      const meta = raw.formats?.[format] || {}
      return [format, {
        size: validSize(meta.size),
        sha256: validSha256(meta.sha256),
        source: typeof meta.source === 'string' ? meta.source.trim() : '',
        version: typeof meta.version === 'string' && meta.version.trim() ? meta.version : '',
        corrected: typeof meta.corrected === 'boolean' ? meta.corrected : undefined,
        url: typeof meta.url === 'string' && meta.url ? meta.url : '',
        registered: Boolean(raw.formats && typeof raw.formats === 'object' && Object.prototype.hasOwnProperty.call(raw.formats, format))
      }]
    })),
    sizeStates: {}
  }
}

function normalizeWholeRow(raw, year, listingPrecision) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const rawPrecision = typeof raw.precision === 'string' ? raw.precision.trim().toLowerCase() : ''
  let precision = ''
  if (listingPrecision === 'native') precision = (rawPrecision && rawPrecision !== 'native') ? '' : 'native'
  else precision = rawPrecision === 'native' ? 'native' : ''
  const version = typeof raw.version === 'string' && raw.version.trim() ? raw.version.trim() : '未标明'
  const source = typeof raw.source === 'string' ? raw.source.trim() : ''
  const formats = Object.fromEntries(['gpkg', 'kml', 'shp', 'geojson'].map(format => {
    const meta = raw.formats?.[format] || {}
    return [format, {
      size: validSize(meta.size),
      sha256: validSha256(meta.sha256),
      source,
      version: typeof meta.version === 'string' && meta.version.trim() ? meta.version.trim() : version,
      corrected: raw.corrected === true || /-corrected$/i.test(source),
      url: typeof meta.url === 'string' && meta.url ? meta.url : '',
      registered: Boolean(raw.formats && typeof raw.formats === 'object' && Object.prototype.hasOwnProperty.call(raw.formats, format))
    }]
  }))
  const layers = Array.isArray(raw.layers)
    ? raw.layers.filter(code => LAYER_CODES.includes(code))
    : []
  return {
    year,
    whole: true,
    layer: null,
    bytes: formats.gpkg ? formats.gpkg.size : null,
    version,
    precision,
    source,
    corrected: raw.corrected === true || /-corrected$/i.test(source),
    sha256: formats.gpkg ? formats.gpkg.sha256 : '',
    materialVersion: '',
    sourceVersion: '',
    sourceSha256: '',
    previewOnly: raw.previewOnly === true,
    previewName: typeof raw.previewName === 'string' ? raw.previewName : '',
    shared: false,
    temporal: '',
    historicalUse: undefined,
    layers,
    indexSha256: validSha256(raw.indexSha256),
    url: typeof raw.url === 'string' ? raw.url : '',
    formats,
    sizeStates: {}
  }
}

function normalizeFile(raw, listingPrecision = '') {
  const year = Number(raw && raw.year)
  if (!Number.isInteger(year) || year < 1949 || year > 2026) return null
  const rawBytes = raw && raw.bytes
  const bytes = rawBytes === null || rawBytes === undefined || rawBytes === '' ? null : Number(rawBytes)
  const source = typeof raw?.source === 'string' ? raw.source.trim() : ''
  const rowPrecision = downloadPrecisionValue(raw?.precision)
  const sha256 = validSha256(raw?.sha256)
  const rawLayers = raw?.layers && typeof raw.layers === 'object' && !Array.isArray(raw.layers) ? raw.layers : null
  let layers = null
  if (rawLayers) {
    layers = {}
    for (const code of LAYER_CODES) {
      const layerRow = normalizeLayerRow(rawLayers[code], year, code, listingPrecision)
      if (layerRow) layers[code] = layerRow
    }
  }
  return {
    year,
    bytes: validSize(bytes),
    version: typeof raw.version === 'string' && raw.version.trim() ? raw.version : '未标明',
    precision: rowPrecision || (listingPrecision === 'native' ? 'native' : ''),
    source,
    corrected: raw?.corrected === true || /-corrected$/i.test(source),
    sha256,
    url: typeof raw.url === 'string' && raw.url ? raw.url : '',
    formats: Object.fromEntries(['kml', 'shp', 'geojson'].map(format => {
      const meta = raw.formats?.[format] || {}
      return [format, {
        size: validSize(meta.size),
        sha256: validSha256(meta.sha256),
        source: typeof meta.source === 'string' ? meta.source.trim() : '',
        version: typeof meta.version === 'string' && meta.version.trim() ? meta.version : '',
        corrected: typeof meta.corrected === 'boolean' ? meta.corrected : undefined,
        url: typeof meta.url === 'string' && meta.url ? meta.url : '',
        registered: Boolean(raw.formats && typeof raw.formats === 'object' && Object.prototype.hasOwnProperty.call(raw.formats, format))
      }]
    })),
    layers,
    whole: normalizeWholeRow(raw?.whole, year, listingPrecision),
    sizeStates: {}
  }
}

const sortedFiles = computed(() => [...files.value].sort((a, b) => a.year - b.year))
const yearOptions = computed(() => years.value)
// 精度标签只按行绑定（响应级判定在 normalizeFile 时写入各行），不用全局 OR 泄漏。
function rowPrecisionKind(file) {
  if (!file) return ''
  if (downloadPrecisionValue(file.precision) === 'native') return 'native'
  return ''
}

function formatYearRanges(years) {
  const sorted = [...new Set(years)].sort((a, b) => a - b)
  if (!sorted.length) return ''
  const ranges = []
  let start = sorted[0]
  let prev = sorted[0]
  for (let index = 1; index <= sorted.length; index += 1) {
    const current = sorted[index]
    if (current === prev + 1) { prev = current; continue }
    ranges.push(start === prev ? String(start) : `${start}–${prev}`)
    start = current
    prev = current
  }
  return ranges.join('、')
}
const correctedYearsText = computed(() => formatYearRanges(files.value.filter((file) => file.corrected).map((file) => file.year)))
const hasLocalSource = computed(() => files.value.some((file) => file.source))

const segments = computed(() => {
  const result = []
  const knownYears = new Set()
  const available = yearOptions.value.length
    ? yearOptions.value
    : sortedFiles.value.map((file) => file.year)
  for (const def of SEGMENT_DEFS) {
    const ys = available.filter((year) => year >= def.from && year <= def.to)
    if (!ys.length) continue
    result.push({ key: def.key, label: ys[0] === ys[ys.length - 1] ? String(ys[0]) : `${ys[0]}–${ys[ys.length - 1]}`, years: ys, count: ys.length })
    ys.forEach((year) => knownYears.add(year))
  }
  const rest = available.filter((year) => !knownYears.has(year))
  if (rest.length) {
    result.push({ key: 'other', label: `${rest[0]}–${rest[rest.length - 1]}`, years: rest, count: rest.length })
  }
  return result
})

const currentSegment = computed(() => {
  return segments.value.find((segment) => segment.key === activeSegment.value) || segments.value[0] || { key: '', label: '', years: [], count: 0 }
})

// 年度目录只来自 /api/files 原生精度范围（scope.availableYears / 实际 files 年份）；file 只在该年元数据真实就绪后附上。
const visibleYears = computed(() => [...currentSegment.value.years].reverse().map((year) => ({
  year,
  file: sortedFiles.value.find((file) => file.year === year) || null
})))

const selectedFile = computed(() => sortedFiles.value.find((file) => file.year === selectedYear.value) || null)

// ---- Layer selection (layer=maritime|county|prefecture|province) ----
// 无 layer：保留旧整年整包 URL 语义；新版普通页只对可信原精度元数据出链。
// 有 layer：仅认该年该层的可信原精度元数据（含来源/物料版本绑定与所选格式
// size+SHA），缺层/未知/非原精度一律不出链、不回落整包或简化。
const SHA256_HEX_RE = /^[0-9a-f]{64}$/

function isTrustedNativeRow(file) {
  if (!file) return false
  if (rowPrecisionKind(file) !== 'native') return false
  if (!Number.isInteger(file.year) || file.year < 1949 || file.year > 2026) return false
  if (file.layer) {
    if (!LAYER_CODES.includes(file.layer)) return false
    if (!SHA256_HEX_RE.test(file.sourceSha256 || '')) return false
    if (typeof file.materialVersion !== 'string' || !file.materialVersion) return false
    if (file.layer === 'maritime') {
      if (file.shared !== true) return false
      if (file.historicalUse !== false) return false
      if (file.temporal !== 'shared-modern-reference') return false
    }
  }
  return true
}

// 图层/四层整包模式下所选格式必须同时具备可信大小与 SHA-256 元数据命中才允许出链。
function strictFormatMetaReady(file, format) {
  if (!file || (!file.layer && !file.whole)) return false
  if (format === 'gpkg') {
    return validSize(file.bytes) !== null && SHA256_HEX_RE.test(file.sha256 || '')
  }
  const meta = file.formats?.[format]
  return validSize(meta?.size) !== null && SHA256_HEX_RE.test(meta?.sha256 || '')
}
function layerFormatMetaReady(file, format) {
  return Boolean(file && file.layer) && strictFormatMetaReady(file, format)
}
// 四层同年 canonical 索引绑定完整且格式元数据命中，才把整年整包视为四层整包。
function wholeCompleteForFormat(row, format) {
  if (!row || row.whole !== true || !isTrustedNativeRow(row)) return false
  if (!Array.isArray(row.layers) || row.layers.length !== LAYER_CODES.length
    || !LAYER_CODES.every(code => row.layers.includes(code))) return false
  if (!SHA256_HEX_RE.test(row.indexSha256 || '')) return false
  return strictFormatMetaReady(row, format)
}
function wholeAllFormatsReady(row) {
  if (!row || row.whole !== true) return false
  return ['gpkg', 'kml', 'shp', 'geojson'].every(format => wholeCompleteForFormat(row, format))
}

function legacyAvailableFormats(file) {
  if (!file || file.whole || !isTrustedNativeRow(file)) return []
  return ALL_FORMATS.filter((format) => {
    if (format === 'gpkg') return validSize(file.bytes) !== null && typeof file.url === 'string' && file.url.startsWith('/api/download?')
    return Boolean(file.formats?.[format]?.registered)
  })
}

const layerMode = computed(() => selectedLayer.value !== null)
const layerInvalid = computed(() => selectedLayer.value === INVALID_LAYER)
const activeLayerCode = computed(() => LAYER_CODES.includes(selectedLayer.value) ? selectedLayer.value : null)
const activeLayerLabel = computed(() => activeLayerCode.value ? LAYER_LABELS[activeLayerCode.value] : '')
const selectedLayerFile = computed(() => {
  const code = activeLayerCode.value
  const file = selectedFile.value
  if (!code || !file) return null
  return (file.layers && file.layers[code]) || null
})
const layerTrusted = computed(() => Boolean(activeLayerCode.value)
  && selectedLayerFile.value?.layer === activeLayerCode.value
  && isTrustedNativeRow(selectedLayerFile.value)
  && selectedLayerFile.value.year === selectedYear.value)
const layerFormatReady = computed(() => layerTrusted.value && layerFormatMetaReady(selectedLayerFile.value, selectedFormat.value))
const selectedWholeFile = computed(() => {
  if (layerMode.value || !selectedFile.value || !selectedFile.value.whole) return null
  return wholeCompleteForFormat(selectedFile.value.whole, selectedFormat.value)
    ? selectedFile.value.whole
    : null
})
const selectedAvailableFormats = computed(() => {
  if (layerMode.value) {
    if (!activeLayerCode.value || layerInvalid.value || !layerTrusted.value) return []
    return ALL_FORMATS.filter((format) => layerFormatMetaReady(selectedLayerFile.value, format))
  }
  const file = selectedFile.value
  if (!file) return []
  if (file.whole) return ALL_FORMATS.filter((format) => wholeCompleteForFormat(file.whole, format))
  return legacyAvailableFormats(file)
})
function syncSelectedFormat() {
  const formats = selectedAvailableFormats.value
  if (!formats.length) return
  if (formats.includes(selectedFormat.value)) return
  selectedFormat.value = formats.includes('gpkg') ? 'gpkg' : formats[0]
}
watch(selectedAvailableFormats, syncSelectedFormat, { immediate: true, flush: 'sync' })
const activeFile = computed(() => {
  if (selectedLayer.value === null) {
    if (!selectedFile.value) return null
    if (selectedFile.value.whole) {
      return wholeCompleteForFormat(selectedFile.value.whole, selectedFormat.value) ? selectedFile.value.whole : selectedFile.value
    }
    return selectedFile.value
  }
  if (!activeLayerCode.value) return null
  return layerTrusted.value ? selectedLayerFile.value : null
})
function isPreviewWholeRow(row) {
  if (!row || typeof row !== 'object') return false
  if (row.previewOnly === true) return true
  return typeof row.previewName === 'string' && row.previewName.trim() !== ''
}
function isVerifiedWholeFourLayerRow(row, format = '') {
  if (!row || row.whole !== true || row.precision !== 'native' || isPreviewWholeRow(row)) return false
  if (!Array.isArray(row.layers) || row.layers.length !== LAYER_CODES.length) return false
  if (!LAYER_CODES.every((code) => row.layers.includes(code))) return false
  if (!SHA256_HEX_RE.test(row.indexSha256 || '')) return false
  if (format) return strictFormatMetaReady(row, format)
  return true
}
const showWholeFourLayerNote = computed(() => isVerifiedWholeFourLayerRow(activeFile.value, selectedFormat.value))
const layerNotice = computed(() => {
  if (!layerMode.value) return null
  if (selectionState.value !== 'ready') return null
  if (layerInvalid.value) return { kind: 'error', text: '图层参数无效，请从页面选项重新选择图层。' }
  if (!selectedLayerFile.value) return { kind: 'notice', text: `${selectedYear.value} 年暂未提供「${activeLayerLabel.value}」图层，不提供下载。` }
  if (!layerTrusted.value) return { kind: 'error', text: `「${activeLayerLabel.value}」图层下载信息未通过校验，暂不可用。` }
  if (!layerFormatReady.value) return { kind: 'notice', text: `「${activeLayerLabel.value}」图层的 ${formatLabel.value} 格式暂不可用。` }
  return null
})
const showReadyPanel = computed(() => {
  if (selectionState.value !== 'ready') return false
  if (!layerMode.value) return Boolean(selectedFile.value)
  return Boolean(activeFile.value) && layerNotice.value === null
})
// 统一出链规则：year + layer(if any) + format 都要有可信 native 绑定。
const legacyLinkAllowed = computed(() => !layerMode.value
  && selectionState.value === 'ready'
  && Boolean(activeFile.value)
  && isTrustedNativeRow(activeFile.value)
  && selectedAvailableFormats.value.includes(selectedFormat.value))
const layerLinkAllowed = computed(() => layerMode.value
  && selectionState.value === 'ready'
  && Boolean(activeFile.value)
  && layerNotice.value === null
  && isTrustedNativeRow(activeFile.value)
  && layerFormatMetaReady(activeFile.value, selectedFormat.value))
const linkAllowed = computed(() => layerMode.value ? layerLinkAllowed.value : legacyLinkAllowed.value)
const nonNativeLinkNotice = computed(() => {
  if (layerMode.value || selectionState.value !== 'ready' || !selectedFile.value || legacyLinkAllowed.value) return ''
  if (!selectedAvailableFormats.value.length) return '该年份暂未提供可下载格式。'
  if (!selectedAvailableFormats.value.includes(selectedFormat.value)) return `${selectedYear.value} 年未提供 ${formatLabel.value} 格式下载。`
  return '该年份暂不提供下载链接。'
})
const batchFiles = computed(() => {
  if (!layerMode.value) {
    const out = []
    for (const file of sortedFiles.value) {
      if (file.whole) {
        if (wholeCompleteForFormat(file.whole, selectedFormat.value)) out.push(file.whole)
      } else if (isTrustedNativeRow(file) && legacyAvailableFormats(file).includes(selectedFormat.value)) {
        out.push(file)
      }
    }
    return out
  }
  if (!activeLayerCode.value) return []
  const out = []
  for (const file of sortedFiles.value) {
    const layerRow = file.layers ? file.layers[activeLayerCode.value] : null
    if (layerRow && layerRow.layer === activeLayerCode.value
      && isTrustedNativeRow(layerRow) && layerRow.year === file.year
      && layerFormatMetaReady(layerRow, selectedFormat.value)) out.push(layerRow)
  }
  return out
})
function missingYearLabel(item) {
  if (item.year === selectedYear.value) {
    if (selectionState.value === 'loading') return '正在读取'
    if (selectionState.value === 'error') return '读取失败'
    if (selectionState.value === 'empty') return '暂无文件'
  }
  return '待读取'
}
function cardDisplayFile(item) {
  if (!layerMode.value) {
    if (!item.file) return null
    return item.file.whole || item.file
  }
  if (!item.file || !activeLayerCode.value) return null
  const layerRow = item.file.layers ? item.file.layers[activeLayerCode.value] : null
  return isTrustedNativeRow(layerRow) && layerRow.year === item.year ? layerRow : null
}
function cardLinkFile(item) {
  const file = cardDisplayFile(item)
  if (!file) return null
  if (layerMode.value) return layerFormatMetaReady(file, selectedFormat.value) ? file : null
  if (file.whole === true) return wholeCompleteForFormat(file, selectedFormat.value) ? file : null
  return isTrustedNativeRow(file) && legacyAvailableFormats(file).includes(selectedFormat.value) ? file : null
}

// 页脚精度说明跟随当前选中行（图层模式跟随该层行）；无选中行时才按已就绪行共同精度。
const nativePrecision = computed(() => {
  if (layerMode.value) return Boolean(activeFile.value) && rowPrecisionKind(activeFile.value) === 'native'
  return selectedFile.value
    ? rowPrecisionKind(selectedFile.value) === 'native'
    : files.value.length > 0 && files.value.every((file) => rowPrecisionKind(file) === 'native')
})

// Current layer/format rows only: unavailable years are excluded from both the
// available-year count and the total size.
const currentModeRows = computed(() => {
  const rows = []
  for (const file of sortedFiles.value) {
    if (layerMode.value) {
      if (layerInvalid.value || !activeLayerCode.value) continue
      const row = file.layers ? file.layers[activeLayerCode.value] : null
      if (!row || row.layer !== activeLayerCode.value || row.year !== file.year) continue
      if (!isTrustedNativeRow(row) || !layerFormatMetaReady(row, selectedFormat.value)) continue
      rows.push({ file, row })
    } else if (file.whole) {
      if (!wholeCompleteForFormat(file.whole, selectedFormat.value)) continue
      rows.push({ file, row: file.whole })
    } else {
      if (!isTrustedNativeRow(file) || !legacyAvailableFormats(file).includes(selectedFormat.value)) continue
      rows.push({ file, row: file })
    }
  }
  return rows
})
const availableYearCount = computed(() => currentModeRows.value.length)
const totalBytes = computed(() => {
  const rows = currentModeRows.value
  if (!rows.length) return null
  let sum = 0
  for (const { row } of rows) {
    const size = fileSize(row, selectedFormat.value)
    if (size === null) return null
    sum += size
  }
  return sum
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

function downloadUrl(file, format = selectedFormat.value) {
  const params = new URLSearchParams({ year: String(file.year), format })
  // 旧整年链接保持 `year&format` 不变；图层链接按 523 合同追加 `&layer=`。
  if (file && file.layer) params.set('layer', file.layer)
  return `/api/download?${params}`
}

function fileName(file) {
  const base = file.layer ? `CTAmap_${file.year}_${file.layer}` : `CTAmap_${file.year}`
  return selectedFormat.value === 'gpkg' ? `${base}.gpkg` : `${base}_${selectedFormat.value}.zip`
}

async function copySelectedCitation() {
  const file = activeFile.value
  if (!file) return
  const format = selectedFormat.value
  const text = buildCitation(file, format, sizeText(file, format), downloadUrl(file, format))
  try {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
      await navigator.clipboard.writeText(text)
    } else {
      const area = document.createElement('textarea')
      area.value = text
      area.setAttribute('readonly', '')
      area.style.position = 'fixed'
      area.style.opacity = '0'
      document.body.appendChild(area)
      area.select()
      document.execCommand('copy')
      area.remove()
    }
    statusMessage.value = `已复制 ${file.year} 年 ${formatLabels[format] || format} 引用信息。`
  } catch {
    statusMessage.value = '复制失败，请手动复制。'
  }
}

function updateUrl(year) {
  const url = new URL(window.location.href)
  if (year !== null) url.searchParams.set('year', String(year))
  url.searchParams.set('format', selectedFormat.value)
  // 旧 URL 无 layer 保持无 layer；合法图层写入 layer；非法参数保留原样等用户改选。
  if (selectedLayer.value === null) url.searchParams.delete('layer')
  else if (LAYER_CODES.includes(selectedLayer.value)) url.searchParams.set('layer', selectedLayer.value)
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
  // 与 /api/files?year=、normalizeFile 的 1949–2026 口径一致：非法年份返回 null。
  return Number.isInteger(year) && year >= 1949 && year <= 2026 ? year : null
}

async function responseStatusError(response) {
  let detail = ''
  try {
    const body = await response.json()
    if (body && typeof body.error === 'string' && body.error.trim()) {
      detail = sanitizePublicMessage(body.error.trim(), '')
    }
  } catch {}
  if (response.status === 503) return new Error('下载服务暂不可用，请稍后重试。')
  const safeDetail = detail && !/\/api\/|HTTP\s*\d|rootVersion|scope|coverage|partial|featureId|stack|TypeError|ReferenceError|JSON/i.test(detail)
    ? detail
    : ''
  return new Error(safeDetail || '下载信息暂时不可用，请稍后重试。')
}

function normalizeYearList(raw) {
  const seen = new Set()
  for (const value of raw) {
    const year = Number(value)
    if (Number.isInteger(year) && year >= 1949 && year <= 2026) seen.add(year)
  }
  return [...seen].sort((a, b) => a - b)
}

async function fetchFilesList(year = null, options = {}) {
  const target = year === null ? '/api/files' : `/api/files?year=${encodeURIComponent(year)}`
  const timeout = createTimeoutAbort(options.timeoutMs ?? FILES_TIMEOUT_MS)
  try {
    const response = await fetch(target, {
      cache: 'no-store',
      headers: { Accept: 'application/json' },
      signal: timeout.signal
    })
    if (!response.ok) throw await responseStatusError(response)
    const payload = await response.json()
    if (!payload || !Array.isArray(payload.files)) {
      throw new Error('文件清单格式不正确')
    }
    let scopeYears = null
    if (payload.scope !== undefined) {
      if (!payload.scope || !Array.isArray(payload.scope.availableYears)) {
        throw new Error('下载范围格式不正确')
      }
      scopeYears = normalizeYearList(payload.scope.availableYears)
    }
    // 失败响应（非 2xx、error 载荷）已在上方排除，只有成功清单才判定原生精度。
    const headerPrecision = response.headers && typeof response.headers.get === 'function'
      ? response.headers.get('X-CTAmap-Precision')
      : ''
    const listingPrecision = detectDownloadPrecision(payload, headerPrecision)
    // 仅接受明确标注 native 的年度清单；缺失或非原精度清单一律不渲染、不出链。
    if (listingPrecision !== 'native') return { listingPrecision, entries: [] }
    const byYear = new Map()
    for (const raw of payload.files) {
      const file = normalizeFile(raw, listingPrecision)
      if (file) byYear.set(file.year, file)
    }
    return {
      listingPrecision,
      entries: [...byYear.values()].sort((a, b) => a.year - b.year),
      scopeYears
    }
  } catch (err) {
    if (timeout.timedOut()) {
      const error = new Error('下载清单读取超时')
      error.code = 'timeout'
      throw error
    }
    throw err
  } finally {
    timeout.cleanup()
  }
}

// 总范围只由无 year 的 /api/files 响应更新；单年 ?year= 响应即便带 scope 也只补元数据。
function applyTotalScope(listing) {
  if (Array.isArray(listing.scopeYears)) {
    years.value = [...listing.scopeYears]
    return
  }
  years.value = [...new Set(listing.entries.map((file) => file.year))].sort((a, b) => a - b)
}

// 元数据缓存按响应中每行的真实年份入表：只补缺失年份，不覆写已有条目；
// 绝不把另一年份的行误配给请求年份（缺请求年份时由调用方进入 empty 状态）。
function mergeYearRows(listing) {
  const byYear = new Map(files.value.map((file) => [file.year, file]))
  for (const entry of listing.entries) {
    if (!byYear.has(entry.year)) byYear.set(entry.year, entry)
  }
  files.value = [...byYear.values()].sort((a, b) => a.year - b.year)
}

// 规则：selectionToken 每次选年（含 popstate）递增；异步响应只有 token 仍为
// 最新时才可更新选中态（CTA/错误/空态）。过期响应只补元数据缓存，绝不替换
// 最新选年的界面状态。同一年在途请求复用，不重复发。
function loadYearMeta(year, token) {
  if (token !== selectionToken) return
  selectionState.value = 'loading'
  selectionError.value = ''
  const cached = files.value.find((file) => file.year === year)
  if (cached) {
    selectionState.value = 'ready'
    return
  }
  let pending = yearInflight.get(year)
  if (!pending) {
    pending = fetchFilesList(year).finally(() => {
      if (yearInflight.get(year) === pending) yearInflight.delete(year)
    })
    yearInflight.set(year, pending)
  }
  pending.then((listing) => {
    // 单年 year-filtered 响应只补元数据，不覆盖 /api/files 总 scope 的年份选项。
    if (listing.listingPrecision !== 'native') throw new Error('下载清单精度未确认')
    mergeYearRows(listing)
    if (token !== selectionToken) return
    syncSelectedFormat()
    if (!manifestPrecision.value && listing.listingPrecision) manifestPrecision.value = listing.listingPrecision
    const target = files.value.find((file) => file.year === year) || null
    selectionState.value = target ? 'ready' : 'empty'
  }).catch((err) => {
    if (token !== selectionToken) return
    // 该年若已由其它可信入口（例如显式全清单的同绑定行）提供，晚到的单年失败不改写状态。
    if (files.value.some((file) => file.year === year)) {
      selectionState.value = 'ready'
      selectionError.value = ''
      return
    }
    selectionState.value = 'error'
    selectionError.value = `${year} 年下载信息加载失败，请稍后重试。`
  })
}

function selectYear(year, options = {}) {
  const target = Number(year)
  const known = yearOptions.value.includes(target) || sortedFiles.value.some((file) => file.year === target)
  if (!Number.isInteger(target) || !known) return
  selectionToken += 1
  requestedYearNotice.value = ''
  selectedYear.value = target
  syncSelectedFormat()
  const segment = segments.value.find((item) => item.years.includes(target))
  if (segment) activeSegment.value = segment.key
  if (options.updateUrl !== false) updateUrl(target)
  statusMessage.value = `已选择 ${target} 年。`
  loadYearMeta(target, selectionToken)
}

function retrySelection() {
  const year = selectedYear.value
  if (year === null) {
    loadFiles()
    return
  }
  selectionToken += 1
  loadYearMeta(year, selectionToken)
}

function selectSegment(segment) {
  activeSegment.value = segment.key
  if (segment.years.includes(selectedYear.value)) {
    statusMessage.value = `正在浏览 ${segment.label} 年段，当前选年 ${selectedYear.value} 年。`
    return
  }
  const latest = segment.years[segment.years.length - 1]
  if (latest !== undefined) selectYear(latest)
}

// 显式加载旧完整清单 GET /api/files：不自动触发、并发去重；成功只补缺失年份
// 元数据、不改当前选年与既有条目；失败只标记 fullList 状态并给出重试按钮。
async function loadFullList(timeoutMs = FILES_TIMEOUT_MS) {
  if (fullListState.value === 'loading') return
  fullListState.value = 'loading'
  fullListError.value = ''
  const request = ++fullListRequestId
  try {
    const listing = await fetchFilesList(null, { timeoutMs })
    if (request !== fullListRequestId) return
    if (listing.listingPrecision !== 'native') throw new Error('下载清单精度未确认')
    mergeYearRows(listing)
    applyTotalScope(listing)
    syncSelectedFormat()
    if (!manifestPrecision.value && listing.listingPrecision) manifestPrecision.value = listing.listingPrecision
    fullListState.value = 'ready'
    if (selectedYear.value !== null
      && selectionState.value !== 'ready'
      && selectionState.value !== 'error'
      && files.value.some((file) => file.year === selectedYear.value)) {
      selectionState.value = 'ready'
      selectionError.value = ''
    }
  } catch (err) {
    if (request !== fullListRequestId) return
    fullListState.value = 'error'
    fullListError.value = '全部年度清单读取失败，请稍后重试。'
  }
}

async function loadFiles(timeoutMs = FILES_TIMEOUT_MS) {
  const request = ++catalogRequestId
  loading.value = true
  error.value = ''
  selectionError.value = ''
  fullListState.value = 'idle'
  fullListError.value = ''
  try {
    // 下载可选年份只认 /api/files 原生精度范围，不借用地图 /api/years 或 78 兜底。
    const listing = await fetchFilesList(null, { timeoutMs })
    if (request !== catalogRequestId) return
    if (listing.listingPrecision !== 'native') throw new Error('下载清单精度未确认')
    mergeYearRows(listing)
    applyTotalScope(listing)
    syncSelectedFormat()
    if (!manifestPrecision.value && listing.listingPrecision) manifestPrecision.value = listing.listingPrecision
    if (!years.value.length) {
      selectedYear.value = null
      selectionState.value = 'empty'
      loading.value = false
      return
    }
    const requested = readYearParam()
    const target = requested !== null && years.value.includes(requested) ? requested : years.value[years.value.length - 1]
    loading.value = false
    selectYear(target)
    requestedYearNotice.value = requested !== null && requested !== target
      ? `${requested} 年不在当前下载目录，已选择 ${target} 年。`
      : ''
  } catch (err) {
    if (request !== catalogRequestId) return
    error.value = '下载年份暂不可用，请稍后重试。'
    loading.value = false
  }
}

function syncFromUrl() {
  const requested = readYearParam()
  syncingUrl = true
  try {
    selectedFormat.value = readFormatParam()
    selectedLayer.value = readLayerParam()
    if (requested === null) return
    if (requested !== selectedYear.value) {
      selectYear(requested, { updateUrl: false })
    }
    syncSelectedFormat()
  } finally {
    syncingUrl = false
  }
}

onMounted(() => {
  loadFiles()
  window.addEventListener('popstate', syncFromUrl)
})

onUnmounted(() => {
  catalogRequestId += 1
  selectionToken += 1
  fullListRequestId += 1
  sizeRequestId += 1
  sizeController?.abort()
  window.removeEventListener('popstate', syncFromUrl)
})
</script>

<template>
  <div class="downloads">
    <header class="page-head">
      <h1>下载年度行政区划数据</h1>
      <p class="lede">选择年份、图层和格式，下载当年行政区划数据。年度包为发布快照，不含后续协作修订；当前可下载年份以本页显示为准。</p>
      <p class="license-note">
        本次发行的项目原创部分采用 <a href="https://creativecommons.org/licenses/by/4.0/deed.zh-hans" target="_blank" rel="noopener noreferrer">CC BY 4.0</a> 许可（允许商业复用，须署名并注明修改）；第三方材料（含共享现代十段线等）适用其原声明。旧 ZIP/GPKG 中“研究预览”“仅限下载”等历史文本与本次团队授权冲突的，以本次团队授权为准；许可及第三方权利边界以 <a href="/data-license.txt">/data-license.txt</a> 为准，各下载文件版本与 SHA-256 以 <a href="/data-release.json">/data-release.json</a> 为准，不扩展第三方权利，不承诺第三方独占权。
      </p>
    </header>



    <div v-if="error && yearOptions.length" class="state state--error" role="alert">
      <p>{{ error }}</p>
      <button type="button" class="button button--quiet" @click="loadFiles()">重试读取下载目录</button>
    </div>

    <p v-if="loading" class="state" role="status">正在读取可下载年份…</p>

    <div v-else-if="error && !yearOptions.length" class="state state--error" role="alert">
      <p>{{ error }}</p>
      <button type="button" class="button button--quiet" @click="loadFiles()">重新读取</button>
    </div>

    <p v-else-if="!yearOptions.length" class="state" role="status">
      暂未提供可下载的年度文件，请稍后重试。
    </p>

    <template v-else>
      <p v-if="requestedYearNotice" class="state" role="status">{{ requestedYearNotice }}</p>
      <section class="selection" aria-labelledby="selection-title">
        <div class="selection__year">
          <label for="quick-year" id="selection-title" class="field-label">选择年份</label>
          <select id="quick-year" class="quick-year" :value="selectedYear" @change="selectYear($event.target.value)">
            <option v-for="year in [...yearOptions].reverse()" :key="year" :value="year">{{ year }} 年</option>
          </select>
          <p class="selection__number">{{ selectedYear }}<span>年</span></p>
          <p class="selection__batch">十段线 / 省级 / 地级 / 县级分层可选</p>
          <div class="selection__layer">
            <span class="field-label">图层选择</span>
            <div class="layer-options" role="group" aria-label="下载图层">
              <button
                v-for="opt in LAYER_OPTIONS"
                :key="opt.value || 'all'"
                type="button"
                class="layer-option"
                :class="{ 'layer-option--active': selectedLayer === opt.value }"
                :aria-pressed="selectedLayer === opt.value ? 'true' : 'false'"
                :data-layer="opt.value || ''"
                @click="selectLayer(opt.value)"
              >{{ opt.label }}</button>
            </div>
            <p class="layer-note">十段线为现代参考线，各年共用同一几何。</p>
          </div>
        </div>

        <div v-if="showReadyPanel" class="selection__facts">
          <AnnualFormat
            v-if="selectedAvailableFormats.length"
            v-model="selectedFormat"
            :available="selectedAvailableFormats"
            :layer="layerMode ? activeLayerCode : null"
            :layers="activeFile && Array.isArray(activeFile.layers) ? activeFile.layers : null"
          />
          <p v-if="showWholeFourLayerNote" class="state" role="note">包含省、地、县与十段线四层数据。</p>
          <p v-if="activeFile.previewOnly" class="state" role="note">本机预览数据（{{ activeFile.previewName }}）。</p>
          <UnitCountSummary
            :year="selectedYear"
            :level="selectedLayer || 'all'"
            scope="all"
            :loading="selectionState === 'loading' || loading"
            :error="selectionState === 'error' ? selectionError : ''"
            compact
          />
        </div>
        <div v-else class="selection__facts selection__facts--state">
          <div v-if="selectionState === 'error'" class="state state--error" role="alert">
            <p>{{ selectionError }}</p>
            <button type="button" class="button button--quiet" @click="retrySelection">重试读取 {{ selectedYear }} 年下载信息</button>
          </div>
          <div v-else-if="selectionState === 'empty'" class="state" role="status">
            <p>{{ selectedYear }} 年暂无可下载文件。</p>
            <button type="button" class="button button--quiet" @click="retrySelection">重试读取 {{ selectedYear }} 年下载信息</button>
          </div>
          <div v-else-if="layerNotice" class="state" :class="{ 'state--error': layerNotice.kind === 'error' }" :role="layerNotice.kind === 'error' ? 'alert' : 'status'">
            <p>{{ layerNotice.text }}</p>
          </div>
          <p v-else class="state" role="status">正在读取 {{ selectedYear }} 年下载信息…</p>
        </div>

        <div v-if="showReadyPanel" class="selection__actions">
          <template v-if="linkAllowed">
            <a
              class="button button--primary download-cta"
              :href="downloadUrl(activeFile)"
              :download="fileName(activeFile)"
              :title="`${activeFile.year} 年 · ${formatLabel} · ${sizeText(activeFile)}`"
              :aria-label="`下载 ${activeFile.year} 年${layerMode ? activeLayerLabel : ''}数据（${formatLabel}）`"
            >
              <span class="download-cta__title">一键下载 {{ activeFile.year }} 年{{ layerMode ? activeLayerLabel : '' }}数据</span>
              <span class="download-cta__meta"><template v-if="layerMode">{{ activeLayerLabel }} · </template>{{ formatLabel }} · {{ sizeText(activeFile) }}</span>
            </a>
            <button type="button" class="button button--quiet" @click="copySelectedCitation">复制引用信息</button>
            <BatchDownload :year="selectedYear" :format="selectedFormat" :files="batchFiles" :calculate-size="calculateSelectedSize" @select-year="selectYear" @retry-size="calculateSelectedSize()" @refresh-files="loadFullList()" />
            <a class="text-link" :href="`/years/${activeFile.year}/`">查看 {{ activeFile.year }} 年资料 →</a>
          </template>
          <p v-else class="state" role="status">{{ nonNativeLinkNotice }}</p>
        </div>
      </section>

      <section class="browse" aria-labelledby="browse-title">
        <div class="section-head">
          <h2 id="browse-title">按年份选择</h2>
          <p class="section-meta">目录 {{ yearOptions.length }} 个年度 · 已加载的当前{{ layerMode ? (activeLayerCode ? activeLayerLabel : '图层') : '整年整包' }} {{ formatLabel }} 可用 {{ availableYearCount }} 个<template v-if="availableYearCount && totalBytes !== null"> · 合计 {{ formatSize(totalBytes) }}</template></p>
        </div>

        <div class="full-list">
          <p v-if="fullListState === 'loading'" class="state" role="status">正在读取全部年份…</p>
          <template v-else-if="fullListState === 'error'">
            <p class="state state--error" role="alert">{{ fullListError }}</p>
            <button type="button" class="button button--quiet" @click="loadFullList()">重试加载全部年份</button>
          </template>
          <template v-else-if="fullListState === 'idle' && sortedFiles.length < yearOptions.length">
            <button type="button" class="button button--quiet" @click="loadFullList()">加载全部年份</button>
            <span class="section-meta">按需加载全部年份，不影响当前年份下载。</span>
          </template>
          <p v-else-if="fullListState === 'ready'" class="section-meta">已加载全部年份（已就绪 {{ sortedFiles.length }} 个）。</p>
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
            v-for="item in visibleYears"
            :key="item.year"
            class="year-card"
            :class="{ 'year-card--active': selectedYear === item.year }"
          >
            <button
              type="button"
              class="year-card__select"
              :aria-pressed="selectedYear === item.year ? 'true' : 'false'"
              :title="cardDisplayFile(item) ? `${item.year} 年 · ${formatLabel} · ${sizeText(cardDisplayFile(item))}` : `${item.year} 年 · 选择后读取下载信息`"
              @click="selectYear(item.year)"
            >
              <span class="year-card__year">{{ item.year }}</span>
              <span class="year-card__meta">
                <template v-if="cardDisplayFile(item)">
                  <span>{{ sizeText(cardDisplayFile(item)) }}</span>
                  <span class="dot" aria-hidden="true"></span>
                  <span>{{ formatLabel }}</span>
                  <span v-if="selectedYear === item.year" class="year-card__current">当前</span>
                </template>
                <template v-else>
                  <span>{{ !item.file ? `下载信息${missingYearLabel(item)}` : (layerMode ? (activeLayerCode ? '该图层暂不可用' : '图层无效') : '下载信息暂不可用') }}</span>
                </template>
              </span>
            </button>
            <a
              v-if="cardLinkFile(item)"
              class="year-card__download"
              :href="downloadUrl(cardLinkFile(item))"
              :download="fileName(cardLinkFile(item))"
              :aria-label="`下载 ${item.year} 年 ${formatLabel}`"
            >下载</a>
            <span v-else class="year-card__pending">{{ !item.file ? missingYearLabel(item) : (cardDisplayFile(item) ? '该格式暂不可用' : '暂不可用') }}</span>
          </li>
        </ul>
      </section>
    </template>

    <footer class="page-foot">
      <details class="page-notes">
        <summary>
          <span>版本说明与引用</span>
          <span class="page-notes__hint">展开查看</span>
        </summary>
        <div class="page-notes__body">
          <template v-if="nativePrecision">
            <p>
              年度数据为 CTAmap 团队修订公开版（1949–2026）原始精度成果，几何保留原始顶点，不代表法定测绘精度；<template v-if="correctedYearsText">其中 {{ correctedYearsText }} 年已应用经审核的修正版；</template>Shapefile、KML、GeoJSON 为同精度格式转换。
            </p>
          </template>
          <template v-else>
            <p>页面仅展示可信原始精度年度包，不使用简化版替代。</p>
          </template>
          <p>
            1949–1979 年早期数据为研究参考，详见<a href="/guide/#early-data">早期数据说明</a>，或<a href="/guide/">阅读完整资料与使用说明</a>。
          </p>
          <p>
            项目原创部分许可：<a href="https://creativecommons.org/licenses/by/4.0/deed.zh-hans" target="_blank" rel="noopener noreferrer">CC BY 4.0</a>（允许商业复用，须署名并注明修改）；第三方材料适用其原声明。详见 <a href="/data-license.txt">/data-license.txt</a> 与 <a href="/data-release.json">/data-release.json</a>。
          </p>
        </div>
      </details>
      <p class="historical-entry">
        历史 Zenodo v2.0（2000–2026）仅对应旧版记录，不追溯适用本次许可：
        <a href="https://doi.org/10.5281/zenodo.22179207" target="_blank" rel="noopener noreferrer">DOI 10.5281/zenodo.22179207</a>。
      </p>
    </footer>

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

.license-note {
  margin-top: 10px;
  padding: 4px 0 4px 14px;
  border-left: 2px solid var(--teal, #087f78);
  font-size: 12.5px;
  line-height: 1.7;
  color: var(--ink-muted, #6b7f8a);
}

.license-note a {
  font-weight: 600;
  color: var(--teal-deep, #05635e);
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
  border-color: var(--color-danger-line);
  border-style: solid;
  background: var(--color-danger-wash);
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
  box-shadow: var(--shadow-raised);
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
  background: var(--color-surface-raised);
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

.selection__layer {
  margin-top: 14px;
}

.layer-options {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 8px;
}

.layer-option {
  padding: 6px 10px;
  border: 1px solid var(--line-strong, #cfc7b6);
  border-radius: var(--radius-pill);
  background: var(--color-surface-raised);
  font-size: 12px;
  line-height: 1.4;
  color: var(--ink-soft, #3c5766);
  cursor: pointer;
}

.layer-option:not(.layer-option--active):hover {
  border-color: var(--teal, #087f78);
  color: var(--ink, #142f40);
}

.layer-option--active {
  border-color: var(--ink, #142f40);
  background: var(--ink, #142f40);
  color: var(--color-text-inverse);
}

.layer-note {
  margin: 8px 0 0;
  font-size: 12px;
  line-height: 1.55;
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

.fact--sha {
  grid-template-columns: 64px minmax(0, 1fr);
}

.fact__sha {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 12px;
  font-weight: 500;
  line-height: 1.5;
  word-break: break-all;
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
  background: var(--color-surface-raised);
  color: var(--teal-deep, #05635e);
  font-size: 13px;
  font-weight: 600;
  line-height: 1.45;
  cursor: pointer;
  transition: background-color var(--duration-base) var(--ease-standard);
}

.selection__actions :deep(.batch-trigger:hover) {
  background: var(--color-accent-wash);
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
  transition: background-color var(--duration-base) var(--ease-standard), border-color var(--duration-base) var(--ease-standard), color var(--duration-base) var(--ease-standard), box-shadow var(--duration-base) var(--ease-standard);
}

.button:hover {
  background: var(--color-ink-wash);
  color: var(--ink, #142f40);
}

.button--primary {
  border-color: var(--teal-deep, #05635e);
  background: var(--teal-deep, #05635e);
  color: var(--color-accent-contrast);
}

.button--primary:hover {
  border-color: var(--ink, #142f40);
  background: var(--ink, #142f40);
  color: var(--color-text-inverse);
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
  transition: background-color var(--duration-base) var(--ease-standard), border-color var(--duration-base) var(--ease-standard), color var(--duration-base) var(--ease-standard);
}

.segment:hover {
  border-color: var(--teal, #087f78);
  color: var(--ink, #142f40);
}

.segment--active {
  border-color: var(--ink, #142f40);
  background: var(--ink, #142f40);
  color: var(--color-text-inverse);
}

.segment--active:hover {
  color: var(--color-text-inverse);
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
  transition: border-color var(--duration-base) var(--ease-standard), background-color var(--duration-base) var(--ease-standard), box-shadow var(--duration-base) var(--ease-standard);
}

.year-card:hover {
  border-color: var(--line-strong, #cfc7b6);
  background: var(--color-surface-raised);
}

.year-card--active {
  border-color: var(--teal, #087f78);
  background: var(--color-surface-raised);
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
  color: var(--color-accent-contrast);
}

.year-card--active .year-card__download:hover {
  border-left-color: var(--ink, #142f40);
  background: var(--ink, #142f40);
  color: var(--color-text-inverse);
}

.year-card__pending {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  align-self: stretch;
  padding: 10px 14px;
  border-left: 1px solid var(--line, #e3ded2);
  font-size: 12px;
  color: var(--ink-muted, #6b7f8a);
}

.full-list {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
  margin-top: 12px;
}

.selection__facts--state {
  grid-column: span 2;
}

.selection__facts--state .state {
  margin-top: 0;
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

.historical-entry {
  margin: 10px 0 0;
  color: var(--ink-muted, #6b7f8a);
}

.historical-entry a {
  font-weight: 600;
  color: var(--teal-deep, #05635e);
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


/* ===== UI-DOWNLOADS round2: progressive enhancement (additive only) ===== */

/* 现代选择器渐进增强（带降级）：支持 :has() 的浏览器中，当操作区没有可下载主按钮
   （仅状态提示）时，把青绿强调渐变收为中性内嵌面，避免“无链接却像可下载区”。
   不支持 :has() 时整条被 @supports 忽略，沿用上方既有渐变，布局/功能不变。 */
@supports selector(:has(*)) {
  .selection__actions:not(:has(.download-cta)) {
    background: var(--color-surface-sunken);
  }
}

/* 强制颜色（Windows 高对比度）降级：tokens.css 已把语义色板切到系统色、
   base.css 已处理焦点环与 [aria-pressed] 高亮。这里仅补齐本页依赖半透明叠色、
   渐变与彩色阴影的装饰表面——退化为系统 Canvas 底并移除辉光阴影，让系统
   CanvasText/LinkText 文字接管。实底主按钮（.button--primary / 激活下载项）
   不在此覆盖背景，其文字/底色由 --color-accent-contrast 与 LinkText/Canvas
   语义配对，避免白字白底。正常配色下本媒体块不生效。 */
@media (forced-colors: active) {
  .selection,
  .selection__actions,
  .state,
  .state--error,
  .page-notes__body,
  .year-card,
  .page-notes summary::before {
    background: Canvas;
    box-shadow: none;
  }

  .download-cta,
  .button--primary.download-cta:hover,
  .button--primary.download-cta {
    box-shadow: none;
  }
}
</style>
