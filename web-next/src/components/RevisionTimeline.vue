<script setup>
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import RevisionSource from './RevisionSource.vue'
import { summarizeRevisionProvenance } from '../atlas/revisionSource.js'

const props = defineProps({
  year: { type: [Number, String], default: null }
})

const YEAR_MIN = 1949
const YEAR_MAX = 2026
const API_PATH = '/api/reviews'
const ATLAS_PATH = '/atlas/'
const VALUE_LIMIT = 1800
const COLLAPSE_AT = 170

const LEVEL_LABELS = {
  province: '省级',
  prefecture: '地级',
  county: '县级'
}

const LEVEL_ALIASES = {
  province: 'province',
  provincial: 'province',
  province_level: 'province',
  provincelevel: 'province',
  省级: 'province',
  prefecture: 'prefecture',
  prefecture_level: 'prefecture',
  prefecturelevel: 'prefecture',
  city: 'prefecture',
  地级: 'prefecture',
  county: 'county',
  county_level: 'county',
  countylevel: 'county',
  district: 'county',
  县级: 'county'
}

const FIELD_LABELS = {
  name: '名称',
  names: '名称',
  code: '区划代码',
  adcode: '区划代码',
  note: '备注',
  remark: '备注',
  geometry: '几何',
  geom: '几何',
  geoms: '几何',
  shape: '几何',
  boundary: '边界',
  outline: '轮廓',
  level: '行政级别',
  province: '所属省份',
  provincename: '所属省份',
  province_name: '所属省份',
  provincecode: '省份代码',
  province_code: '省份代码',
  featureid: '要素 ID',
  feature_id: '要素 ID',
  parent: '上级区划',
  parentid: '上级区划',
  parent_id: '上级区划',
  year: '年份',
  kind: '类别',
  type: '类型',
  area: '面积',
  population: '人口',
  centroid: '中心点',
  bbox: '外包框'
}

const GEOMETRY_FIELD_RE = /^(geometry|geoms?|geom|the_geom|wkb_geometry|shape|boundary|outline|geo|coordinates)$/u
const GEOMETRY_TYPE_RE = /^(Point|MultiPoint|LineString|MultiLineString|Polygon|MultiPolygon|GeometryCollection|Feature|FeatureCollection)$/i
const WKT_RE = /^(?:SRID=\d+;\s*)?(?:POINT|LINESTRING|POLYGON|MULTIPOINT|MULTILINESTRING|MULTIPOLYGON|GEOMETRYCOLLECTION)\s*[\((]/i

const query = ref('')
const typeFilter = ref('all')
const sortOrder = ref('desc')
const expanded = ref(new Set())
const rawHistory = ref([])
const loading = ref(true)
const error = ref('')
const nextCursor = ref('')
const loadingMore = ref(false)
const moreError = ref('')

let requestSeq = 0
let controller = null

function clip(value, max) {
  const text = value == null ? '' : String(value)
  return text.length > max ? `${text.slice(0, max)}…` : text
}

function textOf(value, max = 200) {
  if (value == null || typeof value === 'object') return ''
  return clip(String(value).replace(/\s+/g, ' ').trim(), max)
}

function toYear(value) {
  if (value == null || value === '') return null
  const year = Number(value)
  return Number.isInteger(year) && year >= YEAR_MIN && year <= YEAR_MAX ? year : null
}

const activeYear = computed(() => toYear(props.year))

function normalizeLevel(value) {
  const key = String(value == null ? '' : value).trim().toLowerCase()
  return LEVEL_ALIASES[key] || ''
}

function normalizeField(value) {
  return String(value == null ? '' : value).trim()
}

function fieldLabel(field) {
  const raw = normalizeField(field)
  if (!raw) return '未标注字段'
  return FIELD_LABELS[raw.toLowerCase()] || clip(raw.replace(/\s+/g, ' '), 18)
}

function isGeometryFieldName(field) {
  const name = normalizeField(field).toLowerCase()
  if (!name) return false
  return GEOMETRY_FIELD_RE.test(name) || name.includes('geom') || name.includes('几何')
}

function looksLikeGeometry(value) {
  if (!value) return false
  if (typeof value === 'object') {
    if (Array.isArray(value)) return false
    if (typeof value.type === 'string' && GEOMETRY_TYPE_RE.test(value.type.trim())) return true
    return Boolean(value.geometry && typeof value.geometry === 'object')
  }
  if (typeof value === 'string') {
    const text = value.trim()
    if (!text) return false
    const head = text.slice(0, 320)
    if (WKT_RE.test(head)) return true
    if (head.charCodeAt(0) === 123 && /"type"\s*:/.test(head)) {
      return /"coordinates"\s*:/.test(head) || /"geometry"\s*:/.test(head) || /"geometries"\s*:/.test(head)
    }
  }
  return false
}

function rawText(value) {
  if (typeof value === 'string') return value.length > VALUE_LIMIT ? `${value.slice(0, VALUE_LIMIT)}…` : value
  if (typeof value === 'number' || typeof value === 'boolean' || typeof value === 'bigint') return String(value)
  if (value && typeof value === 'object') {
    try {
      const text = JSON.stringify(value)
      if (typeof text !== 'string') return '（无法显示）'
      return text.length > VALUE_LIMIT ? `${text.slice(0, VALUE_LIMIT)}…` : text
    } catch {
      return '（无法显示）'
    }
  }
  return ''
}

/**
 * 生成时间线中的值预览。
 * 几何类内容只给文字说明，绝不输出坐标，也不绘制任何几何。
 */
function makePreview(value, { geometry, geometryField, geometryVerified, side }) {
  const empty = value == null || (typeof value === 'string' && value.trim() === '')
  if (geometry) {
    if (empty) {
      return { full: '未提供', short: '未提供', long: false, absent: true }
    }
    let label = '几何数据（不绘制）'
    if (geometryField) {
      if (geometryVerified) label = '几何数据（不绘制）'
      else if (side === 'old') label = '原始几何（不绘制）'
      else label = '几何数据（未核验，不绘制）'
    }
    return { full: label, short: label, long: false, absent: false }
  }
  if (empty) {
    return { full: '未提供', short: '未提供', long: false, absent: true }
  }
  if (looksLikeGeometry(value)) {
    return { full: '几何数据（不绘制）', short: '几何数据（不绘制）', long: false, absent: false }
  }
  const full = rawText(value).replace(/\r\n?/g, '\n').trim()
  if (!full) {
    return { full: '未提供', short: '未提供', long: false, absent: true }
  }
  const chars = Array.from(full)
  const long = chars.length > COLLAPSE_AT || full.split('\n').length > 4
  const short = long ? `${chars.slice(0, COLLAPSE_AT).join('').trimEnd()}…` : full
  return { full, short, long, absent: false }
}

function parseTime(value) {
  const text = textOf(value, 40)
  if (!text) return null
  const time = new Date(text).getTime()
  return Number.isNaN(time) ? null : time
}

function formatDateTime(value) {
  const text = textOf(value, 40)
  if (!text) return ''
  const date = new Date(text)
  if (Number.isNaN(date.getTime())) return text
  const pad = (n) => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

function buildMapHref({ featureId, year, level, province }) {
  if (!featureId) return ''
  const params = new URLSearchParams()
  if (year) params.set('year', String(year))
  if (/^\d{6}$/.test(province)) params.set('province', province)
  if (level && LEVEL_LABELS[level]) params.set('level', level)
  params.set('featureId', featureId)
  return `${ATLAS_PATH}?${params.toString()}`
}

function normalizeItem(raw, index) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null

  const id = textOf(raw.id, 40)
  const featureId = textOf(raw.featureId ?? raw.targetFeatureId, 160)
  const name = textOf(raw.name, 90)
  const field = textOf(raw.field, 60)
  const fieldIsGeo = isGeometryFieldName(field)
  const isGeometry = fieldIsGeo || looksLikeGeometry(raw.newValue) || looksLikeGeometry(raw.oldValue)
  const geometryVerified = raw.geometryVerified === true
  const geometryUnverified = isGeometry && !geometryVerified

  const oldPreview = makePreview(raw.oldValue, {
    geometry: isGeometry,
    geometryField: fieldIsGeo,
    geometryVerified,
    side: 'old'
  })
  const newPreview = makePreview(raw.newValue, {
    geometry: isGeometry,
    geometryField: fieldIsGeo,
    geometryVerified,
    side: 'new'
  })

  const year = toYear(raw.year) ?? activeYear.value
  const level = normalizeLevel(raw.level)
  const levelText = level ? LEVEL_LABELS[level] : textOf(raw.level, 16)
  const province = textOf(raw.province, 40)
  const sourceInfo = summarizeRevisionProvenance(raw, { view: 'history' })
  const source = textOf(sourceInfo.source.segments.map((part) => part.text).join(' '), 320)
  const createdAt = textOf(raw.createdAt, 40)
  const reviewedAt = textOf(raw.reviewedAt, 40)
  const createdAtLabel = formatDateTime(createdAt)
  const reviewedAtLabel = formatDateTime(reviewedAt)
  const primaryTime = reviewedAtLabel || createdAtLabel
  const primaryTimeLabel = reviewedAtLabel
    ? `采纳 ${reviewedAtLabel}`
    : createdAtLabel
      ? `提交 ${createdAtLabel}`
      : '时间未注明'

  let secondaryDate = ''
  if (reviewedAtLabel && createdAtLabel) secondaryDate = `提交 ${createdAtLabel}`
  else if (reviewedAtLabel && !createdAtLabel) secondaryDate = '提交时间未记录'
  else if (!reviewedAtLabel && createdAtLabel) secondaryDate = '采纳时间未记录'

  const displayName = name || featureId || '未命名要素'
  const showFeatureId = Boolean(name && featureId && name !== featureId)
  const location = [levelText, province].filter(Boolean).join(' · ')
  const label = fieldLabel(field)
  const mapHref = buildMapHref({ featureId, year, level, province })

  const geometryNote = geometryUnverified
    ? '几何修订尚未完成核验，时间线不绘制该几何，仅保留文字记录；地图跳转只定位原始要素。'
    : '时间线仅以文字记录几何修订，不绘制几何；地图跳转只定位原始要素。'

  const jumpTitle = isGeometry
    ? `在地图中定位 ${displayName}（${geometryUnverified ? '修订几何未核验，不叠加' : '不绘制修订几何'}）`
    : `在地图中查看 ${displayName}`

  const searchText = [
    id,
    featureId,
    name,
    field,
    label,
    oldPreview.full,
    newPreview.full,
    source,
    province,
    levelText,
    year ?? '',
    isGeometry ? '几何 未核验 不绘制' : '属性'
  ]
    .join(' ')
    .toLowerCase()

  return {
    key: `${id || featureId || 'row'}-${index}`,
    order: index,
    id,
    featureId,
    name,
    displayName,
    showFeatureId,
    field,
    fieldLabel: label,
    isGeometry,
    geometryUnverified,
    geometryNote,
    oldPreview,
    newPreview,
    year,
    level,
    location,
    province,
    source,
    createdAt,
    reviewedAt,
    createdAtLabel,
    reviewedAtLabel,
    primaryTime,
    primaryTimeLabel,
    secondaryDate,
    sortTime: parseTime(reviewedAt || createdAt),
    mapHref,
    jumpTitle,
    searchText
  }
}

const items = computed(() => {
  const list = Array.isArray(rawHistory.value) ? rawHistory.value : []
  const out = []
  for (let index = 0; index < list.length; index++) {
    const item = normalizeItem(list[index], index)
    if (item) out.push(item)
  }
  return out
})

const queryTokens = computed(() =>
  query.value
    .trim()
    .toLowerCase()
    .split(/\s+/)
    .filter(Boolean)
    .slice(0, 8)
)

const queryMatched = computed(() => {
  const tokens = queryTokens.value
  if (!tokens.length) return items.value
  return items.value.filter((item) => tokens.every((token) => item.searchText.includes(token)))
})

const typeCounts = computed(() => {
  let attribute = 0
  let geometry = 0
  for (const item of queryMatched.value) {
    if (item.isGeometry) geometry++
    else attribute++
  }
  return { all: queryMatched.value.length, attribute, geometry }
})

const typeOptions = computed(() => [
  { key: 'all', label: '全部', count: typeCounts.value.all },
  { key: 'attribute', label: '属性修订', count: typeCounts.value.attribute },
  { key: 'geometry', label: '几何', count: typeCounts.value.geometry }
])

const visibleItems = computed(() => {
  let list = queryMatched.value
  if (typeFilter.value === 'geometry') list = list.filter((item) => item.isGeometry)
  else if (typeFilter.value === 'attribute') list = list.filter((item) => !item.isGeometry)

  const sorted = list.slice()
  const descending = sortOrder.value !== 'asc'
  sorted.sort((a, b) => {
    if (a.sortTime != null && b.sortTime != null && a.sortTime !== b.sortTime) {
      return descending ? b.sortTime - a.sortTime : a.sortTime - b.sortTime
    }
    if (a.sortTime != null && b.sortTime == null) return -1
    if (a.sortTime == null && b.sortTime != null) return 1
    return descending ? a.order - b.order : b.order - a.order
  })
  return sorted
})

const hasActiveFilter = computed(() => query.value.trim() !== '' || typeFilter.value !== 'all')

const summaryText = computed(() => {
  const total = items.value.length
  const count = visibleItems.value.length
  const order = sortOrder.value === 'asc' ? '最早优先' : '最新优先'
  if (hasActiveFilter.value) {
    return `筛选出 ${count} 条 · 已加载 ${total} 条${nextCursor.value ? '，可继续加载' : ''}`
  }
  return `已加载 ${total} 条已采纳修订${nextCursor.value ? '，可继续加载' : ''} · ${order}`
})

const emptyTitle = computed(() => (activeYear.value ? `${activeYear.value} 年暂无已采纳修订` : '暂无已采纳修订'))

function isExpanded(key, side) {
  return expanded.value.has(`${key}:${side}`)
}

function toggleExpanded(key, side) {
  const token = `${key}:${side}`
  const next = new Set(expanded.value)
  if (next.has(token)) next.delete(token)
  else next.add(token)
  expanded.value = next
}

function shownPreview(preview, key, side) {
  return isExpanded(key, side) ? preview.full : preview.short
}

function resetFilters() {
  query.value = ''
  typeFilter.value = 'all'
}

function endpoint(year, cursor) {
  const params = new URLSearchParams({ status: 'accepted', history: '1' })
  if (year) params.set('year', String(year))
  if (cursor) params.set('cursor', cursor)
  return `${API_PATH}?${params.toString()}`
}

function userError(message) {
  const issue = new Error(message)
  issue.userFacing = true
  return issue
}

function readNextCursor(data) {
  if (!data || typeof data !== 'object') return ''
  const cursor = data.nextCursor
  return typeof cursor === 'string' ? cursor.trim().slice(0, 2048) : ''
}

function historyRowKey(row, fallback) {
  if (!row || typeof row !== 'object' || Array.isArray(row)) return `row:${fallback}`
  const id = textOf(row.id, 60)
  if (id) return `id:${id}`
  const scalar = (value) => (value && typeof value === 'object' ? 'object' : textOf(value, 120))
  const base = [
    textOf(row.featureId ?? row.targetFeatureId, 160),
    textOf(row.field, 60),
    textOf(row.createdAt, 40),
    textOf(row.reviewedAt, 40),
    scalar(row.oldValue),
    scalar(row.newValue)
  ]
    .filter(Boolean)
    .join('|')
  return base ? `row:${base}` : `row:${fallback}`
}

async function fetchPage(year, cursor, signal) {
  let response
  try {
    response = await fetch(endpoint(year, cursor), {
      signal,
      headers: { Accept: 'application/json' }
    })
  } catch (networkError) {
    if (networkError?.name === 'AbortError' || signal.aborted) throw networkError
    throw userError('网络连接失败，请稍后重试。')
  }
  if (!response.ok) {
    throw userError(
      response.status === 404
        ? '修订历史接口暂不可用。'
        : `修订历史暂时不可用（HTTP ${response.status}）。`
    )
  }
  let data = null
  try {
    data = await response.json()
  } catch (parseError) {
    if (parseError?.name === 'AbortError' || signal.aborted) throw parseError
    data = null
  }
  if (!data || !Array.isArray(data.history)) {
    throw userError('修订历史数据格式不正确。')
  }
  return { history: data.history, cursor: readNextCursor(data) }
}

async function load() {
  const seq = ++requestSeq
  controller?.abort()
  const ctrl = new AbortController()
  controller = ctrl
  let timedOut = false
  const timer = setTimeout(() => {
    timedOut = true
    ctrl.abort()
  }, 15000)

  loading.value = true
  loadingMore.value = false
  error.value = ''
  moreError.value = ''
  nextCursor.value = ''
  try {
    const page = await fetchPage(activeYear.value, '', ctrl.signal)
    if (seq !== requestSeq) return
    rawHistory.value = page.history
    nextCursor.value = page.cursor
  } catch (issue) {
    if (seq !== requestSeq) return
    if (issue?.name === 'AbortError' && !timedOut) return
    rawHistory.value = []
    if (timedOut) error.value = '请求超时，请重试。'
    else if (issue?.userFacing) error.value = issue.message
    else error.value = '修订历史暂时不可用，请稍后重试。'
  } finally {
    clearTimeout(timer)
    if (seq === requestSeq) loading.value = false
  }
}

async function loadMore() {
  if (loading.value || loadingMore.value || !nextCursor.value) return
  const seq = ++requestSeq
  controller?.abort()
  const ctrl = new AbortController()
  controller = ctrl
  const cursor = nextCursor.value
  let timedOut = false
  const timer = setTimeout(() => {
    timedOut = true
    ctrl.abort()
  }, 15000)

  loadingMore.value = true
  moreError.value = ''
  try {
    const page = await fetchPage(activeYear.value, cursor, ctrl.signal)
    if (seq !== requestSeq) return
    const seen = new Set(rawHistory.value.map((row, index) => historyRowKey(row, index)))
    const additions = []
    page.history.forEach((row, index) => {
      const key = historyRowKey(row, `${rawHistory.value.length + index}`)
      if (seen.has(key)) return
      seen.add(key)
      additions.push(row)
    })
    rawHistory.value = rawHistory.value.concat(additions)
    if (!page.cursor || page.cursor === cursor || !additions.length) nextCursor.value = ''
    else nextCursor.value = page.cursor
  } catch (issue) {
    if (seq !== requestSeq) return
    if (issue?.name === 'AbortError' && !timedOut) return
    if (timedOut) moreError.value = '加载更多超时，请重试。'
    else if (issue?.userFacing) moreError.value = issue.message
    else moreError.value = '加载更多失败，请重试。'
  } finally {
    clearTimeout(timer)
    if (seq === requestSeq) loadingMore.value = false
  }
}

watch(
  activeYear,
  () => {
    query.value = ''
    typeFilter.value = 'all'
    sortOrder.value = 'desc'
    expanded.value = new Set()
    rawHistory.value = []
    load()
  },
  { immediate: true }
)

onBeforeUnmount(() => {
  requestSeq++
  controller?.abort()
  controller = null
})
</script>

<template>
  <section class="rev-timeline" aria-labelledby="revision-timeline-title" :aria-busy="loading || loadingMore">
    <div class="rt-shell">
      <header class="rt-head">
        <div class="rt-head__main">
          <p class="rt-eyebrow">Collaborative revisions</p>
          <h2 id="revision-timeline-title" class="rt-title">已采纳修订时间线</h2>
          <p class="rt-sub">已采纳的协作修改，可按关键词与类型查询，并跳转到地图中的原始要素。</p>
        </div>
        <div v-if="!loading && !error && items.length" class="rt-head__count" aria-hidden="true">
          <strong>{{ items.length }}</strong>
          <span>条已加载</span>
        </div>
      </header>

      <div v-if="!loading && !error && items.length" class="rt-tools">
        <label class="rt-search">
          <svg class="rt-search__icon" viewBox="0 0 16 16" fill="none" aria-hidden="true">
            <circle cx="7" cy="7" r="4.6" stroke="currentColor" stroke-width="1.4" />
            <path d="M10.6 10.6 14 14" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" />
          </svg>
          <input
            v-model="query"
            class="rt-search__input"
            type="search"
            maxlength="120"
            autocomplete="off"
            spellcheck="false"
            placeholder="搜索名称、要素 ID、字段、内容或依据"
            aria-label="搜索已采纳修订"
          />
          <button
            v-if="query"
            type="button"
            class="rt-search__clear"
            aria-label="清空搜索"
            @click="query = ''"
          >×</button>
        </label>

        <div class="rt-filter" role="group" aria-label="按修订类型筛选">
          <button
            v-for="option in typeOptions"
            :key="option.key"
            type="button"
            class="rt-filter__btn"
            :class="{ 'is-active': typeFilter === option.key }"
            :aria-pressed="typeFilter === option.key"
            @click="typeFilter = option.key"
          >
            {{ option.label }}<span class="rt-filter__count">{{ option.count }}</span>
          </button>
        </div>

        <label class="rt-sort">
          <span class="rt-sort__label">排序</span>
          <select v-model="sortOrder" aria-label="排序方式">
            <option value="desc">最新优先</option>
            <option value="asc">最早优先</option>
          </select>
        </label>
      </div>

      <div class="rt-body">
        <!-- 加载中 -->
        <div v-if="loading" class="rt-skeleton" role="status" aria-live="polite">
          <span class="rt-visually-hidden">正在加载已采纳修订…</span>
          <div v-for="n in 3" :key="n" class="rt-skeleton__row" aria-hidden="true">
            <span class="rt-skeleton__dot"></span>
            <div class="rt-skeleton__card">
              <span class="rt-skeleton__line rt-skeleton__line--short"></span>
              <span class="rt-skeleton__line rt-skeleton__line--title"></span>
              <span class="rt-skeleton__line rt-skeleton__line--body"></span>
              <span class="rt-skeleton__line rt-skeleton__line--foot"></span>
            </div>
          </div>
        </div>

        <!-- 加载失败 -->
        <div v-else-if="error" class="rt-state rt-state--error" role="alert">
          <span class="rt-state__icon" aria-hidden="true">!</span>
          <h3>修订时间线暂时不可用</h3>
          <p>{{ error }}</p>
          <button type="button" class="rt-retry" @click="load">重新加载</button>
        </div>

        <!-- 无数据 -->
        <div v-else-if="!items.length" class="rt-state rt-state--empty" role="status">
          <span class="rt-state__icon" aria-hidden="true">
            <svg viewBox="0 0 16 16" fill="none"><path d="M3.2 4.4h9.6M3.2 8h6.2M3.2 11.6h4.2" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" /></svg>
          </span>
          <span class="rt-state__text">
            <strong>{{ emptyTitle }}</strong>
            <span>已采纳的协作修改会按时间显示在这里。</span>
          </span>
        </div>

        <template v-else>
          <p class="rt-summary" role="status" aria-live="polite">{{ summaryText }}</p>

          <div v-if="!visibleItems.length" class="rt-state rt-state--empty rt-state--filtered" role="status">
            <span class="rt-state__text">
              <strong>没有匹配的修订</strong>
              <span>换个关键词，或清除筛选条件。</span>
            </span>
            <button type="button" class="rt-clear" @click="resetFilters">清除筛选</button>
          </div>

          <ol v-else class="rt-list" aria-label="已采纳修订记录">
            <li
              v-for="item in visibleItems"
              :key="item.key"
              class="rt-item"
              :class="{ 'rt-item--geometry': item.isGeometry }"
            >
              <span class="rt-item__marker" aria-hidden="true">
                <svg v-if="item.isGeometry" viewBox="0 0 16 16" fill="none">
                  <path d="M2.8 5.4 6 3.4l4 1.9 3.2-1.6v7.9L10 13.6l-4-1.9-3.2 1.6V5.4Z" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round" />
                </svg>
                <svg v-else viewBox="0 0 16 16" fill="none">
                  <path d="M3.4 11.8 6.6 8l2.3 2.2 3.7-5.2" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" />
                </svg>
              </span>

              <article class="rt-card">
                <header class="rt-card__top">
                  <div class="rt-card__tags">
                    <span class="rt-badge rt-badge--time" :title="item.primaryTime || ''">
                      <svg viewBox="0 0 16 16" fill="none" aria-hidden="true">
                        <circle cx="8" cy="8" r="5.4" stroke="currentColor" stroke-width="1.3" />
                        <path d="M8 4.8v3.4l2.2 1.2" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round" />
                      </svg>
                      {{ item.primaryTimeLabel }}
                    </span>
                    <span class="rt-badge" :class="item.isGeometry ? 'rt-badge--warn' : 'rt-badge--field'">{{ item.fieldLabel }}</span>
                    <span v-if="item.geometryUnverified" class="rt-badge rt-badge--warn">几何未核验 · 不绘制</span>
                    <span v-else-if="item.isGeometry" class="rt-badge rt-badge--muted">几何 · 不绘制</span>
                    <span v-if="item.year" class="rt-badge rt-badge--plain">{{ item.year }} 年</span>
                  </div>
                  <span v-if="item.id" class="rt-card__id" :title="`#${item.id}`">#{{ item.id }}</span>
                </header>

                <div class="rt-card__headline">
                  <div class="rt-card__identity">
                    <h3 class="rt-card__name">{{ item.displayName }}</h3>
                    <p v-if="item.showFeatureId || item.location" class="rt-card__meta">
                      <span v-if="item.showFeatureId" class="rt-card__fid">要素 <code>{{ item.featureId }}</code></span>
                      <span v-if="item.location">{{ item.location }}</span>
                    </p>
                  </div>
                  <a
                    v-if="item.mapHref"
                    class="rt-jump"
                    :href="item.mapHref"
                    :title="item.jumpTitle"
                    :aria-label="item.jumpTitle"
                  >
                    <svg viewBox="0 0 16 16" fill="none" aria-hidden="true">
                      <path d="M8 14s4.2-3.7 4.2-7.2a4.2 4.2 0 1 0-8.4 0C3.8 10.3 8 14 8 14Z" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round" />
                      <circle cx="8" cy="6.7" r="1.4" stroke="currentColor" stroke-width="1.3" />
                    </svg>
                    <span>{{ item.isGeometry ? '定位原要素' : '地图要素' }}</span>
                    <span class="rt-jump__arrow" aria-hidden="true">↗</span>
                  </a>
                  <span v-else class="rt-jump rt-jump--disabled" aria-disabled="true">缺少要素标识</span>
                </div>

                <div class="rt-change" :class="{ 'rt-change--geometry': item.isGeometry }">
                  <div class="rt-change__col rt-change__col--old">
                    <span class="rt-change__label">修改前</span>
                    <p class="rt-change__value" :class="{ 'is-absent': item.oldPreview.absent }">{{ shownPreview(item.oldPreview, item.key, 'old') }}</p>
                    <button
                      v-if="item.oldPreview.long"
                      type="button"
                      class="rt-more"
                      :aria-expanded="isExpanded(item.key, 'old')"
                      @click="toggleExpanded(item.key, 'old')"
                    >{{ isExpanded(item.key, 'old') ? '收起' : '展开全文' }}</button>
                  </div>
                  <span class="rt-change__arrow" aria-hidden="true">→</span>
                  <div class="rt-change__col rt-change__col--new">
                    <span class="rt-change__label">修改后</span>
                    <p class="rt-change__value" :class="{ 'is-absent': item.newPreview.absent }">{{ shownPreview(item.newPreview, item.key, 'new') }}</p>
                    <button
                      v-if="item.newPreview.long"
                      type="button"
                      class="rt-more"
                      :aria-expanded="isExpanded(item.key, 'new')"
                      @click="toggleExpanded(item.key, 'new')"
                    >{{ isExpanded(item.key, 'new') ? '收起' : '展开全文' }}</button>
                  </div>
                </div>

                <p v-if="item.isGeometry" class="rt-geometry-note">
                  <svg viewBox="0 0 16 16" fill="none" aria-hidden="true">
                    <path d="M8 2.4 14 13H2L8 2.4Z" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round" />
                    <path d="M8 6.4v3" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" />
                    <circle cx="8" cy="11.2" r="0.75" fill="currentColor" />
                  </svg>
                  <span>{{ item.geometryNote }}</span>
                </p>

                <footer class="rt-card__foot">
                  <div class="rt-basis" :class="{ 'is-empty': !item.source }">
                    <span class="rt-basis__label">依据</span>
                    <span class="rt-basis__value"><RevisionSource :review="item" view="history" /></span>
                  </div>
                  <div v-if="item.secondaryDate" class="rt-dates">
                    <span>{{ item.secondaryDate }}</span>
                  </div>
                </footer>
              </article>
            </li>
          </ol>

          <p v-if="visibleItems.length" class="rt-footnote">
            以上为本站已采纳的协作修订，并非 CTAmap 原始研究数据；未核验的几何不绘制。
          </p>

          <div v-if="nextCursor || loadingMore || moreError" class="rt-more-wrap" role="status" aria-live="polite">
            <p v-if="moreError" class="rt-more-error">{{ moreError }}</p>
            <button type="button" class="rt-load-more" :disabled="loadingMore" @click="loadMore">
              <span v-if="loadingMore" class="rt-load-more__spinner" aria-hidden="true"></span>
              {{ loadingMore ? '正在加载…' : moreError ? '重试加载' : '加载更多' }}
            </button>
          </div>
        </template>
      </div>
    </div>
  </section>
</template>

<style scoped>
.rev-timeline {
  --rt-ink: var(--ink, #142f40);
  --rt-ink-soft: var(--ink-soft, #3c5766);
  --rt-muted: var(--ink-muted, #566b74);
  --rt-teal: var(--teal, #087f78);
  --rt-teal-deep: var(--teal-deep, #05635e);
  --rt-amber: #b87318;
  --rt-amber-deep: #7c4d0d;
  --rt-line: var(--line, #e3ded2);
  --rt-line-strong: var(--line-strong, #cfc7b6);
  --rt-serif: var(--font-serif);
  --rt-sans: var(--font-sans);
  --rt-mono: var(--font-mono);

  width: 100%;
  min-width: 0;
  color: var(--rt-ink);
  font-family: var(--rt-sans);
  line-height: 1.6;
}

.rev-timeline *,
.rev-timeline *::before,
.rev-timeline *::after {
  box-sizing: border-box;
}

.rt-shell {
  position: relative;
  overflow: hidden;
  border: 1px solid rgba(207, 199, 182, 0.78);
  border-radius: var(--radius-card);
  background:
    radial-gradient(640px 200px at 100% -10%, rgba(8, 127, 120, 0.085), transparent 70%),
    radial-gradient(480px 180px at -10% 0%, rgba(184, 115, 24, 0.055), transparent 70%),
    linear-gradient(180deg, #fffdf8 0%, #f9f7f1 100%);
  box-shadow:
    0 1px 2px rgba(20, 47, 64, 0.04),
    0 24px 56px -34px rgba(20, 47, 64, 0.28);
}

.rt-shell::before {
  content: "";
  position: absolute;
  inset: 0 0 auto 0;
  height: 3px;
  background: linear-gradient(90deg, var(--rt-teal) 0%, #4aa89e 40%, rgba(184, 115, 24, 0.68) 100%);
  opacity: 0.86;
}

.rt-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 18px;
  padding: 24px 26px 18px;
}

.rt-head__main {
  min-width: 0;
}

.rt-eyebrow {
  margin: 0 0 6px;
  color: var(--rt-teal-deep);
  font-size: 10px;
  font-weight: 700;
  letter-spacing: 0.2em;
  text-transform: uppercase;
}

.rt-title {
  margin: 0;
  color: var(--rt-ink);
  font-family: var(--rt-serif);
  font-size: clamp(20px, 2.4vw, 25px);
  font-weight: 600;
  line-height: 1.25;
  letter-spacing: 0.01em;
}

.rt-sub {
  max-width: 60ch;
  margin: 7px 0 0;
  color: var(--rt-muted);
  font-size: 12.5px;
  line-height: 1.65;
}

.rt-head__count {
  flex-shrink: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  min-width: 68px;
  padding: 8px 12px 9px;
  border: 1px solid rgba(8, 127, 120, 0.18);
  border-radius: var(--radius-card);
  background: rgba(255, 253, 248, 0.72);
}

.rt-head__count strong {
  color: var(--rt-teal-deep);
  font-family: var(--rt-serif);
  font-size: 22px;
  line-height: 1.1;
  font-variant-numeric: tabular-nums;
}

.rt-head__count span {
  color: var(--rt-muted);
  font-size: 10px;
  letter-spacing: 0.08em;
  white-space: nowrap;
}

/* ---------- 搜索与筛选 ---------- */
.rt-tools {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px 12px;
  margin: 0 26px;
  padding: 12px 14px;
  border: 1px solid rgba(207, 199, 182, 0.66);
  border-radius: var(--radius-card);
  background: rgba(255, 253, 248, 0.72);
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.7);
}

.rt-search {
  position: relative;
  flex: 1 1 240px;
  display: flex;
  align-items: center;
  min-width: 0;
  height: 38px;
  padding: 0 8px 0 34px;
  border: 1px solid var(--rt-line-strong);
  border-radius: var(--radius-control);
  background: #fff;
  transition: border-color 0.16s ease, box-shadow 0.16s ease;
}

.rt-search:focus-within {
  border-color: var(--rt-teal);
  box-shadow: 0 0 0 3px rgba(8, 127, 120, 0.12);
}

.rt-search__icon {
  position: absolute;
  left: 11px;
  top: 50%;
  width: 15px;
  height: 15px;
  transform: translateY(-50%);
  color: var(--rt-muted);
  pointer-events: none;
}

.rt-search__input {
  width: 100%;
  min-width: 0;
  height: 100%;
  padding: 0;
  border: 0;
  background: transparent;
  color: var(--rt-ink);
  font: inherit;
  font-size: 13px;
}

.rt-search__input::placeholder {
  color: #94a3a0;
}

.rt-search__input::-webkit-search-cancel-button {
  -webkit-appearance: none;
  appearance: none;
}

.rt-search__clear {
  flex: none;
  display: grid;
  place-items: center;
  width: 22px;
  height: 22px;
  padding: 0;
  border: 0;
  border-radius: 50%;
  background: rgba(20, 47, 64, 0.07);
  color: var(--rt-ink-soft);
  font-size: 15px;
  line-height: 1;
  cursor: pointer;
}

.rt-search__clear:hover {
  background: rgba(20, 47, 64, 0.13);
  color: var(--rt-ink);
}

.rt-filter {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 3px;
  border-radius: var(--radius-control);
  background: rgba(20, 47, 64, 0.06);
}

.rt-filter__btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 30px;
  padding: 0 10px;
  border: 0;
  border-radius: var(--radius-control);
  background: transparent;
  color: var(--rt-ink-soft);
  font: inherit;
  font-size: 12px;
  white-space: nowrap;
  cursor: pointer;
  transition: background-color 0.15s ease, color 0.15s ease, box-shadow 0.15s ease;
}

.rt-filter__btn:hover {
  color: var(--rt-ink);
}

.rt-filter__btn.is-active {
  background: #fffdf8;
  color: var(--rt-ink);
  font-weight: 600;
  box-shadow: 0 1px 3px rgba(20, 47, 64, 0.12);
}

.rt-filter__count {
  color: var(--rt-muted);
  font-family: var(--rt-mono);
  font-size: 10px;
  font-weight: 400;
  font-variant-numeric: tabular-nums;
}

.rt-filter__btn.is-active .rt-filter__count {
  color: var(--rt-teal-deep);
}

.rt-sort {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  height: 38px;
  padding: 0 6px 0 11px;
  border: 1px solid var(--rt-line-strong);
  border-radius: var(--radius-control);
  background: #fff;
  color: var(--rt-muted);
  font-size: 12px;
}

.rt-sort__label {
  white-space: nowrap;
}

.rt-sort select {
  height: 30px;
  padding: 0 2px;
  border: 0;
  background: transparent;
  color: var(--rt-ink);
  font: inherit;
  font-size: 12.5px;
  cursor: pointer;
}

.rev-timeline :where(button, a, select, input, [tabindex]):focus-visible {
  outline: 2px solid var(--rt-teal);
  outline-offset: 2px;
}

/* ---------- 主体 ---------- */
.rt-body {
  padding: 16px 26px 24px;
}

.rt-summary {
  margin: 0 0 12px;
  color: var(--rt-muted);
  font-size: 11.5px;
  letter-spacing: 0.01em;
  overflow-wrap: anywhere;
}

.rt-list {
  position: relative;
  display: flex;
  flex-direction: column;
  gap: 14px;
  margin: 0;
  padding: 0;
  list-style: none;
}

.rt-list::before {
  content: "";
  position: absolute;
  left: 14px;
  top: 18px;
  bottom: 18px;
  width: 1.5px;
  border-radius: var(--radius-pill);
  background: linear-gradient(180deg, rgba(8, 127, 120, 0.38), rgba(207, 199, 182, 0.72) 70%, rgba(207, 199, 182, 0));
  pointer-events: none;
}

.rt-item {
  position: relative;
  padding-left: 42px;
}

.rt-item__marker {
  position: absolute;
  left: 3px;
  top: 18px;
  z-index: 1;
  display: grid;
  place-items: center;
  width: 23px;
  height: 23px;
  border: 2px solid #fffdf8;
  border-radius: 50%;
  background: var(--rt-teal);
  color: #fff;
  box-shadow:
    0 0 0 1px rgba(8, 127, 120, 0.25),
    0 2px 6px rgba(20, 47, 64, 0.18);
}

.rt-item__marker svg {
  width: 12px;
  height: 12px;
}

.rt-item--geometry .rt-item__marker {
  background: linear-gradient(180deg, #c9862d, #a9661a);
  box-shadow:
    0 0 0 1px rgba(184, 115, 24, 0.3),
    0 2px 6px rgba(20, 47, 64, 0.16);
}

.rt-card {
  position: relative;
  padding: 15px 17px 13px;
  border: 1px solid rgba(207, 199, 182, 0.72);
  border-radius: var(--radius-card);
  background: rgba(255, 255, 255, 0.78);
  box-shadow:
    0 1px 2px rgba(20, 47, 64, 0.035),
    0 8px 24px -18px rgba(20, 47, 64, 0.22);
  transition: border-color 0.18s ease, box-shadow 0.18s ease;
}

.rt-card::before {
  content: "";
  position: absolute;
  left: 0;
  top: 14px;
  bottom: 14px;
  width: 2.5px;
  border-radius: 0 var(--radius-xs) var(--radius-xs) 0;
  background: var(--rt-teal);
  opacity: 0.55;
  transition: opacity 0.18s ease;
}

.rt-item--geometry .rt-card::before {
  background: var(--rt-amber);
}

.rt-card:hover {
  border-color: rgba(8, 127, 120, 0.28);
  box-shadow:
    0 2px 4px rgba(20, 47, 64, 0.04),
    0 14px 30px -20px rgba(20, 47, 64, 0.26);
}

.rt-card:hover::before {
  opacity: 1;
}

.rt-card__top {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 9px;
}

.rt-card__tags {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

.rt-badge {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 21px;
  padding: 0 7px;
  border-radius: var(--radius-pill);
  font-size: 10.5px;
  font-weight: 600;
  letter-spacing: 0.015em;
  line-height: 1;
  white-space: nowrap;
}

.rt-badge svg {
  width: 11px;
  height: 11px;
}

.rt-badge--time {
  background: rgba(20, 47, 64, 0.055);
  color: var(--rt-ink-soft);
  font-weight: 500;
  font-variant-numeric: tabular-nums;
}

.rt-badge--field {
  background: rgba(8, 127, 120, 0.1);
  color: var(--rt-teal-deep);
}

.rt-badge--warn {
  background: rgba(184, 115, 24, 0.14);
  color: var(--rt-amber-deep);
}

.rt-badge--muted {
  background: rgba(20, 47, 64, 0.06);
  color: var(--rt-ink-soft);
}

.rt-badge--plain {
  border: 1px solid var(--rt-line);
  background: transparent;
  color: var(--rt-muted);
  font-weight: 500;
}

.rt-card__id {
  flex-shrink: 0;
  max-width: 110px;
  padding-top: 3px;
  overflow: hidden;
  color: #95a4a4;
  font-family: var(--rt-mono);
  font-size: 10px;
  letter-spacing: 0.02em;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.rt-card__headline {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 11px;
}

.rt-card__identity {
  min-width: 0;
}

.rt-card__name {
  margin: 0;
  color: var(--rt-ink);
  font-family: var(--rt-serif);
  font-size: 17px;
  font-weight: 600;
  line-height: 1.35;
  overflow-wrap: anywhere;
}

.rt-card__meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px 10px;
  margin: 4px 0 0;
  color: var(--rt-muted);
  font-size: 11.5px;
}

.rt-card__fid {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.rt-card__meta code {
  padding: 1px 5px;
  border-radius: var(--radius-xs);
  background: rgba(20, 47, 64, 0.055);
  color: var(--rt-ink-soft);
  font-family: var(--rt-mono);
  font-size: 10.5px;
  overflow-wrap: anywhere;
}

.rt-jump {
  flex-shrink: 0;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 31px;
  padding: 0 10px;
  border: 1px solid rgba(8, 127, 120, 0.3);
  border-radius: var(--radius-control);
  background: rgba(8, 127, 120, 0.055);
  color: var(--rt-teal-deep);
  font-size: 12px;
  font-weight: 600;
  text-decoration: none;
  white-space: nowrap;
  transition: background-color 0.16s ease, border-color 0.16s ease, color 0.16s ease;
}

.rt-jump svg {
  width: 14px;
  height: 14px;
  flex: none;
}

.rt-jump:hover {
  border-color: var(--rt-teal);
  background: var(--rt-teal);
  color: #fff;
  text-decoration: none;
}

.rt-jump__arrow {
  font-size: 13px;
  line-height: 1;
  transform: translateY(-1px);
  transition: transform 0.16s ease;
}

.rt-jump:hover .rt-jump__arrow {
  transform: translate(2px, -2px);
}

.rt-jump--disabled,
.rt-jump--disabled:hover {
  border-style: dashed;
  border-color: var(--rt-line-strong);
  background: transparent;
  color: var(--rt-muted);
  font-weight: 500;
  cursor: default;
}

.rt-change {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto minmax(0, 1fr);
  align-items: stretch;
  gap: 8px;
  padding: 10px 11px;
  border: 1px solid rgba(207, 199, 182, 0.62);
  border-radius: var(--radius-card);
  background: rgba(250, 249, 245, 0.78);
}

.rt-change__col {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 3px;
  min-width: 0;
}

.rt-change__label {
  color: var(--rt-muted);
  font-size: 10px;
  font-weight: 600;
  letter-spacing: 0.1em;
}

.rt-change__value {
  width: 100%;
  margin: 0;
  color: var(--rt-ink);
  font-size: 13px;
  line-height: 1.62;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  word-break: break-word;
}

.rt-change__col--old .rt-change__value {
  color: var(--rt-ink-soft);
}

.rt-change__col--new .rt-change__value {
  font-weight: 500;
}

.rt-change__value.is-absent {
  color: #95a4a4;
  font-style: italic;
  font-weight: 400;
}

.rt-change__arrow {
  align-self: center;
  display: grid;
  place-items: center;
  width: 24px;
  height: 24px;
  border-radius: 50%;
  background: rgba(8, 127, 120, 0.09);
  color: var(--rt-teal-deep);
  font-size: 13px;
  line-height: 1;
}

.rt-change--geometry {
  border-color: rgba(184, 115, 24, 0.3);
  background: rgba(184, 115, 24, 0.055);
}

.rt-change--geometry .rt-change__arrow {
  background: rgba(184, 115, 24, 0.16);
  color: var(--rt-amber-deep);
}

.rt-change--geometry .rt-change__col--new .rt-change__value {
  color: var(--rt-amber-deep);
}

.rt-more {
  margin-top: 2px;
  padding: 0;
  border: 0;
  background: transparent;
  color: var(--rt-teal-deep);
  font: inherit;
  font-size: 11px;
  font-weight: 600;
  text-decoration: underline;
  text-decoration-color: rgba(8, 127, 120, 0.35);
  text-underline-offset: 3px;
  cursor: pointer;
}

.rt-more:hover {
  color: var(--rt-teal);
  text-decoration-color: currentColor;
}

.rt-geometry-note {
  display: flex;
  align-items: flex-start;
  gap: 7px;
  margin: 9px 0 0;
  padding: 7px 9px;
  border-left: 2px solid var(--rt-amber);
  border-radius: 0 var(--radius-control) var(--radius-control) 0;
  background: rgba(184, 115, 24, 0.075);
  color: var(--rt-amber-deep);
  font-size: 11.5px;
  line-height: 1.6;
}

.rt-geometry-note svg {
  flex: none;
  width: 14px;
  height: 14px;
  margin-top: 2px;
}

.rt-card__foot {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-start;
  justify-content: space-between;
  gap: 8px 16px;
  margin-top: 11px;
  padding-top: 9px;
  border-top: 1px dashed rgba(207, 199, 182, 0.85);
}

.rt-basis {
  flex: 1 1 220px;
  display: flex;
  align-items: flex-start;
  gap: 7px;
  min-width: 0;
  font-size: 11.5px;
  line-height: 1.55;
}

.rt-basis__label {
  flex-shrink: 0;
  display: inline-flex;
  align-items: center;
  height: 19px;
  padding: 0 5px;
  border-radius: var(--radius-pill);
  background: rgba(8, 127, 120, 0.09);
  color: var(--rt-teal-deep);
  font-size: 10px;
  font-weight: 700;
  letter-spacing: 0.08em;
}

.rt-basis__value {
  min-width: 0;
  color: var(--rt-ink-soft);
  overflow-wrap: anywhere;
  word-break: break-word;
}

.rt-basis.is-empty .rt-basis__label {
  background: rgba(20, 47, 64, 0.055);
  color: var(--rt-muted);
}

.rt-basis.is-empty .rt-basis__value {
  color: #8c9b9c;
  font-style: italic;
}

.rt-dates {
  flex-shrink: 0;
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 3px 10px;
  color: var(--rt-muted);
  font-size: 10.5px;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.rt-footnote {
  margin: 14px 0 0;
  color: #8a9a96;
  font-size: 10.5px;
  line-height: 1.6;
}

.rt-more-wrap {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 6px;
  margin-top: 16px;
}

.rt-more-error {
  margin: 0;
  color: #8a4a42;
  font-size: 11.5px;
}

.rt-load-more {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 7px;
  height: 34px;
  padding: 0 18px;
  border: 1px solid rgba(8, 127, 120, 0.32);
  border-radius: var(--radius-pill);
  background: rgba(255, 253, 248, 0.9);
  color: var(--rt-teal-deep);
  font: inherit;
  font-size: 12.5px;
  font-weight: 600;
  cursor: pointer;
  transition: background-color 0.16s ease, border-color 0.16s ease, color 0.16s ease;
}

.rt-load-more:hover:not(:disabled) {
  border-color: var(--rt-teal);
  background: var(--rt-teal);
  color: #fff;
}

.rt-load-more:disabled {
  opacity: 0.65;
  cursor: default;
}

.rt-load-more__spinner {
  width: 12px;
  height: 12px;
  border: 1.5px solid rgba(8, 127, 120, 0.25);
  border-top-color: var(--rt-teal);
  border-radius: 50%;
  animation: rt-spin 0.7s linear infinite;
}

@keyframes rt-spin {
  to {
    transform: rotate(360deg);
  }
}

/* ---------- 状态 ---------- */
.rt-state {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 8px;
  margin-top: 2px;
  padding: 26px 18px;
  border: 1px dashed rgba(207, 199, 182, 0.9);
  border-radius: var(--radius-card);
  background: rgba(255, 253, 248, 0.55);
  color: var(--rt-muted);
  text-align: center;
}

.rt-state__icon {
  display: grid;
  place-items: center;
  width: 34px;
  height: 34px;
  border-radius: 50%;
  background: rgba(20, 47, 64, 0.055);
  color: var(--rt-ink-soft);
  font-size: 17px;
  font-weight: 600;
}

.rt-state__icon svg {
  width: 16px;
  height: 16px;
}

.rt-state h3 {
  margin: 0;
  color: var(--rt-ink);
  font-family: var(--rt-serif);
  font-size: 15.5px;
  font-weight: 600;
}

.rt-state p {
  max-width: 44ch;
  margin: 0;
  font-size: 12.5px;
  line-height: 1.6;
}

.rt-state--error {
  border-color: rgba(176, 58, 46, 0.3);
  background: rgba(176, 58, 46, 0.045);
}

.rt-state--error .rt-state__icon {
  background: rgba(176, 58, 46, 0.11);
  color: #94352a;
}

.rt-state--error p {
  color: #8a4a42;
}

.rt-retry,
.rt-clear {
  height: 32px;
  margin-top: 4px;
  padding: 0 14px;
  border: 1px solid rgba(8, 127, 120, 0.4);
  border-radius: var(--radius-control);
  background: #fffdf8;
  color: var(--rt-teal-deep);
  font: inherit;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  transition: background-color 0.15s ease, border-color 0.15s ease, color 0.15s ease;
}

.rt-retry:hover,
.rt-clear:hover {
  border-color: var(--rt-teal);
  background: var(--rt-teal);
  color: #fff;
}

.rt-state--empty {
  flex-direction: row;
  justify-content: center;
  gap: 10px;
  padding: 18px 16px;
  text-align: left;
}

.rt-state--empty .rt-state__icon {
  flex: none;
  width: 28px;
  height: 28px;
}

.rt-state__text {
  display: flex;
  flex-direction: column;
  gap: 1px;
}

.rt-state__text strong {
  color: var(--rt-ink);
  font-size: 13px;
  font-weight: 600;
}

.rt-state__text span {
  color: var(--rt-muted);
  font-size: 11.5px;
}

.rt-state--filtered {
  flex-wrap: wrap;
}

.rt-state--filtered .rt-clear {
  margin-top: 0;
}

/* ---------- 加载骨架 ---------- */
.rt-skeleton {
  display: flex;
  flex-direction: column;
  gap: 14px;
  padding: 2px 0;
}

.rt-skeleton__row {
  display: flex;
  align-items: flex-start;
  gap: 12px;
}

.rt-skeleton__dot {
  flex: none;
  width: 23px;
  height: 23px;
  margin-left: 3px;
  border-radius: 50%;
  background: rgba(8, 127, 120, 0.12);
}

.rt-skeleton__card {
  flex: 1;
  display: flex;
  flex-direction: column;
  gap: 9px;
  padding: 16px 17px;
  border: 1px solid rgba(207, 199, 182, 0.55);
  border-radius: var(--radius-card);
  background: rgba(255, 255, 255, 0.55);
}

.rt-skeleton__line {
  display: block;
  height: 10px;
  border-radius: var(--radius-pill);
  background: linear-gradient(
    90deg,
    rgba(20, 47, 64, 0.055) 25%,
    rgba(20, 47, 64, 0.09) 37%,
    rgba(20, 47, 64, 0.055) 63%
  );
  background-size: 400% 100%;
  animation: rt-shimmer 1.5s ease-in-out infinite;
}

.rt-skeleton__line--short {
  width: 34%;
}

.rt-skeleton__line--title {
  width: 52%;
  height: 14px;
}

.rt-skeleton__line--body {
  width: 100%;
  height: 42px;
  border-radius: var(--radius-card);
}

.rt-skeleton__line--foot {
  width: 68%;
}

@keyframes rt-shimmer {
  0% {
    background-position: 100% 50%;
  }
  100% {
    background-position: 0 50%;
  }
}

.rt-visually-hidden {
  position: absolute;
  width: 1px;
  height: 1px;
  padding: 0;
  margin: -1px;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  white-space: nowrap;
  border: 0;
}

/* ---------- 响应式 ---------- */
@media (max-width: 720px) {
  .rt-head {
    gap: 12px;
    padding: 20px 18px 15px;
  }

  .rt-tools {
    margin: 0 18px;
    padding: 10px;
  }

  .rt-body {
    padding: 14px 18px 20px;
  }

  .rt-card__headline {
    flex-direction: column;
    align-items: stretch;
    gap: 9px;
  }

  .rt-jump {
    align-self: flex-start;
  }

  .rt-change {
    grid-template-columns: 1fr;
    gap: 6px;
  }

  .rt-change__arrow {
    justify-self: flex-start;
    width: 22px;
    height: 22px;
    margin-left: 2px;
    transform: rotate(90deg);
  }

  .rt-card__foot {
    flex-direction: column;
    align-items: flex-start;
  }

  .rt-dates {
    justify-content: flex-start;
    white-space: normal;
  }
}

@media (max-width: 520px) {
  .rt-head {
    flex-wrap: wrap;
  }

  .rt-head__count {
    flex-direction: row;
    align-items: baseline;
    gap: 5px;
    min-width: 0;
    padding: 5px 10px;
  }

  .rt-head__count strong {
    font-size: 17px;
  }

  .rt-tools {
    flex-direction: column;
    align-items: stretch;
    margin: 0 12px;
  }

  .rt-search {
    flex: none;
  }

  .rt-filter {
    flex-wrap: wrap;
    justify-content: space-between;
  }

  .rt-filter__btn {
    flex: 1 1 auto;
    justify-content: center;
  }

  .rt-sort {
    justify-content: space-between;
  }

  .rt-body {
    padding: 12px 12px 16px;
  }

  .rt-item {
    padding-left: 34px;
  }

  .rt-list::before {
    left: 11px;
  }

  .rt-item__marker {
    left: 0;
    width: 22px;
    height: 22px;
  }

  .rt-card {
    padding: 13px 12px 11px;
  }

  .rt-card__name {
    font-size: 16px;
  }

  .rt-card__id {
    display: none;
  }

  .rt-badge {
    font-size: 10px;
  }

  .rt-jump {
    height: 30px;
  }

  .rt-state--empty {
    flex-direction: column;
    text-align: center;
  }
}

@media (prefers-reduced-motion: reduce) {
  .rev-timeline *,
  .rev-timeline *::before,
  .rev-timeline *::after {
    animation-duration: 0.001ms !important;
    animation-iteration-count: 1 !important;
    transition-duration: 0.001ms !important;
  }
}
</style>
