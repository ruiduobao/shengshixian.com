<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import RegionExport from '../components/RegionExport.vue'
import MapCanvas from '../atlas/MapCanvas.vue'
import {
  FALLBACK_YEARS,
  fetchCatalog,
  fetchFeatures,
  fetchReviews,
  fetchYears,
  isAbortError
} from '../atlas/api.js'
import { buildScene } from '../atlas/geo.js'
import {
  geometryGate,
  isGeometryProposal,
  looksLikeGeometry,
  proposalFeatureId
} from '../atlas/revisions.js'

const LEVELS = [
  { key: 'province', label: '省级', short: '省' },
  { key: 'prefecture', label: '地级', short: '地' },
  { key: 'county', label: '县级', short: '县' }
]
const LEVEL_LABEL = { province: '省级', prefecture: '地级', county: '县级' }

function normLevel(value) {
  return LEVELS.some((item) => item.key === value) ? value : 'province'
}

function readQuery() {
  const query = new URLSearchParams(window.location.search)
  const rawYear = Number(query.get('year'))
  const yearValue = Number.isInteger(rawYear) && rawYear >= 1949 && rawYear <= 2026 ? rawYear : null
  const rawProvince = query.get('province') || ''
  const feature = (query.get('featureId') || '').trim().slice(0, 160)
  return {
    year: yearValue,
    level: normLevel(query.get('level') || 'province'),
    province: /^\d{6}$/.test(rawProvince) ? rawProvince : '',
    featureId: feature
  }
}

const initialQuery = readQuery()

const mapRef = ref(null)
const searchInput = ref(null)
const searchWrap = ref(null)

const years = ref([])
const yearsWarning = ref('')
const booted = ref(false)
const year = ref(null)
const scrubYear = ref(null)
const level = ref(initialQuery.level)
const province = ref(initialQuery.province)
const lastProvince = ref(initialQuery.province || '')
const featureId = ref(initialQuery.featureId)
const hoverId = ref('')

let hasBooted = false
let pendingFeatureId = initialQuery.featureId || ''

const catalog = ref(null)
const catalogLoading = ref(false)
const catalogError = ref('')

const features = ref([])
const featuresKey = ref('')
const featuresLoading = ref(false)
const featuresError = ref('')

const searchQuery = ref('')
const searchOpen = ref(false)
const searchActive = ref(0)

const showNotes = ref(false)
const showRevisions = ref(false)
const reviews = ref([])
const reviewsLoading = ref(false)
const reviewsError = ref('')
const shareMessage = ref('')
const playing = ref(false)

let catalogSeq = 0
let featureSeq = 0
let reviewSeq = 0
let catalogCtrl = null
let featureCtrl = null
let reviewCtrl = null
let yearsCtrl = null
let inflightKey = ''
let playTimer = null
let scrubTimer = null
let shareTimer = null

const levelLabel = computed(() => LEVEL_LABEL[level.value] || '省级')
const selectedId = computed(() => featureId.value)
const selected = computed(() => {
  if (!featureId.value) return null
  return features.value.find((item) => item.featureId === featureId.value) || null
})
const activeProvince = computed(() => (level.value === 'province' ? 'all' : province.value))

// 本地数据服务启用内伶仃岛归属修正时会在目录中标记 revision；云端公开目录无此字段
const islandRevision = computed(() => catalog.value?.revision === 'neilingding-island')
const selectedIslandRevision = computed(() => {
  if (!islandRevision.value) return false
  const feature = selected.value
  if (!feature) return false
  return feature.provinceCode === '440000' || (feature.level === 'province' && feature.code === '440000')
})
const guangdongContext = computed(() => {
  if (level.value !== 'province' && province.value === '440000') return true
  return selectedIslandRevision.value
})

const provinceOptions = computed(() => {
  const seen = new Set()
  const out = []
  for (const item of catalog.value?.levels?.province || []) {
    if (!/^\d{6}$/.test(item.code) || seen.has(item.code)) continue
    seen.add(item.code)
    out.push({ code: item.code, name: item.name || item.code })
  }
  if (province.value && !seen.has(province.value)) {
    out.push({ code: province.value, name: province.value })
  }
  return out
})

function levelCount(key) {
  const list = catalog.value?.levels?.[key]
  if (!Array.isArray(list) || !list.length) return null
  // 目录条目既可能是要素列表（count=1），也可能是按省汇总（count=该省单元数），求和均可得到总量
  let total = 0
  for (const item of list) {
    if (item && Number.isFinite(item.count) && item.count > 0) total += item.count
  }
  return total > 0 ? total : list.length
}

const loading = computed(() => !booted.value || catalogLoading.value || featuresLoading.value)
const scene = computed(() => buildScene(features.value))
const items = computed(() => scene.value.items)

const yearIndex = computed(() => {
  const index = years.value.indexOf(Number(year.value))
  return index < 0 ? 0 : index
})
const sliderIndex = computed(() => {
  const target = Number(scrubYear.value ?? year.value)
  const index = years.value.indexOf(target)
  return index < 0 ? yearIndex.value : index
})
const yearPct = computed(() => {
  const total = years.value.length
  if (total < 2) return 0
  return (sliderIndex.value / (total - 1)) * 100
})
const ticks = computed(() => {
  const list = years.value
  const total = list.length
  if (total < 2) return []
  return [1949, 1959, 1979, 1995, 2000, 2010, 2026]
    .filter((mark) => list.includes(mark))
    .map((mark) => ({ year: mark, pct: (list.indexOf(mark) / (total - 1)) * 100 }))
})

const emptyState = computed(() => {
  if (loading.value) return null
  if (catalogError.value) {
    return { kind: 'error', title: '目录加载失败', text: catalogError.value, canRetry: true }
  }
  if (featuresError.value) {
    return { kind: 'error', title: '地图数据加载失败', text: featuresError.value, canRetry: true }
  }
  if (!features.value.length) {
    return {
      kind: 'empty',
      title: `${year.value || ''} 年暂无${levelLabel.value}数据`,
      text: level.value === 'province'
        ? '该年份暂无可用的省级单元，可尝试切换年份查看。'
        : '当前省级范围内没有该层级数据，可尝试切换年份、层级或省份。',
      canRetry: false
    }
  }
  return null
})

const notes = computed(() => {
  const list = []
  const y = Number(year.value)
  if (!y) return list
  if (catalog.value?.inherited) {
    list.push({
      key: 'inherit',
      label: '继承数据',
      text: `${y} 年暂无独立成果，当前展示继承自 ${catalog.value.sourceYear ?? '—'} 年的数据。`
    })
  }
  if (islandRevision.value && guangdongContext.value) {
    list.push({
      key: 'island',
      label: '岛屿修正',
      text: '本年度数据已应用内伶仃岛归属修正（广东省）：相关岛屿要素的归属已按审核结果调整，广东省界范围不变。'
    })
  }
  if (y >= 1949 && y <= 1979) {
    list.push({
      key: 'early',
      label: '参考数据',
      text: '1949–1979 年为 R1 分级参考数据，早期边界、隶属关系与名称依据有限史料重建，仅供研究参考。'
    })
  }
  if (y === 1959) {
    list.push({
      key: 'y1959',
      label: '资料受限',
      text: '1959 年原始资料受限，部分单元可能存在缺失、合并或推断处理，请核对后使用。'
    })
  }
  if (y >= 1995 && y <= 1998) {
    list.push({
      key: 'r1',
      label: '已知局限',
      text: '1995–1998 年沿用 R1 成果，存在边界衔接与代码一致性等已知局限，请谨慎使用。'
    })
  }
  list.push({
    key: 'boundary',
    label: '边界声明',
    text: '本图边界为非官方研究边界，仅供学术研究，不作为行政区划或领土主张依据。'
  })
  return list
})

/* ---------- 数据加载 ---------- */

function provinceCodesForLevel(targetLevel) {
  const entries = catalog.value?.levels?.province || []
  const base = entries.map((item) => item.code).filter((code) => /^\d{6}$/.test(code))
  if (targetLevel === 'province' || !base.length) return base
  const levelEntries = catalog.value?.levels?.[targetLevel]
  if (!Array.isArray(levelEntries) || !levelEntries.length) return base
  const byCode = new Map()
  for (const entry of levelEntries) {
    if (!entry || !/^\d{6}$/.test(entry.code)) continue
    const existing = byCode.get(entry.code)
    const count = Number.isFinite(entry.count) ? entry.count : 1
    byCode.set(entry.code, (existing || 0) + count)
  }
  // 目录可能按省汇总（code 为省级代码），借此优先选择在该层级确实有数据的省份
  const preferred = base.filter((code) => {
    const count = byCode.get(code)
    return count == null || count > 0
  })
  return preferred.length ? preferred : base
}

function repairProvince() {
  if (level.value === 'province') return
  const codes = provinceCodesForLevel(level.value)
  if (!codes.length) return
  if (!codes.includes(province.value)) {
    province.value = codes.includes(lastProvince.value)
      ? lastProvince.value
      : (codes.includes('110000') ? '110000' : codes[0])
  }
  if (province.value) lastProvince.value = province.value
}

function resolvePendingSelection() {
  if (!pendingFeatureId) return
  const wanted = pendingFeatureId
  pendingFeatureId = ''
  if (features.value.some((item) => item.featureId === wanted)) {
    featureId.value = wanted
  } else if (featureId.value === wanted) {
    featureId.value = ''
  }
}

async function loadReviews(y) {
  const seq = ++reviewSeq
  reviewCtrl?.abort()
  reviewCtrl = new AbortController()
  reviewsLoading.value = true
  reviewsError.value = ''
  reviews.value = []
  try {
    const list = await fetchReviews(y, reviewCtrl.signal)
    if (seq !== reviewSeq) return
    reviews.value = list
    if (!list.length) showRevisions.value = false
  } catch (error) {
    if (isAbortError(error) || seq !== reviewSeq) return
    reviews.value = []
    reviewsError.value = error?.message || '协作修订数据暂不可用'
    showRevisions.value = false
  } finally {
    if (seq === reviewSeq) reviewsLoading.value = false
  }
}

async function loadFeatures({ force = false } = {}) {
  const y = year.value
  const lv = level.value
  const pv = lv === 'province' ? 'all' : province.value
  if (!y) return
  if (lv !== 'province' && !/^\d{6}$/.test(pv)) {
    featureSeq++
    featureCtrl?.abort()
    featureCtrl = null
    inflightKey = ''
    features.value = []
    featuresKey.value = ''
    featuresError.value = ''
    featuresLoading.value = false
    return
  }
  const key = `${y}|${lv}|${pv}`
  if (!force && key === featuresKey.value && !featuresError.value) return
  if (!force && key === inflightKey && featuresLoading.value) return

  const seq = ++featureSeq
  featureCtrl?.abort()
  featureCtrl = new AbortController()
  inflightKey = key
  if (key !== featuresKey.value) {
    features.value = []
    featuresKey.value = ''
    hoverId.value = ''
  }
  featuresLoading.value = true
  featuresError.value = ''

  try {
    const result = await fetchFeatures({ year: y, level: lv, province: pv }, featureCtrl.signal)
    if (seq !== featureSeq) return
    features.value = result.features
    featuresKey.value = key
    inflightKey = ''
    resolvePendingSelection()
    if (featureId.value && !features.value.some((item) => item.featureId === featureId.value)) {
      featureId.value = ''
    }
    syncUrl()
  } catch (error) {
    if (isAbortError(error) || seq !== featureSeq) return
    inflightKey = ''
    features.value = []
    featuresKey.value = ''
    featuresError.value = error?.message || '要素加载失败'
    stopPlay()
  } finally {
    if (seq === featureSeq) featuresLoading.value = false
  }
}

async function loadCatalog(y) {
  if (!y) return
  const seq = ++catalogSeq
  catalogCtrl?.abort()
  catalogCtrl = new AbortController()
  catalogLoading.value = true
  catalogError.value = ''
  catalog.value = null
  loadReviews(y)
  try {
    const data = await fetchCatalog(y, catalogCtrl.signal)
    if (seq !== catalogSeq) return
    catalog.value = data
    repairProvince()
    syncUrl()
    await loadFeatures({ force: true })
  } catch (error) {
    if (isAbortError(error) || seq !== catalogSeq) return
    catalog.value = null
    catalogError.value = error?.message || '目录加载失败'
    featureSeq++
    featureCtrl?.abort()
    featureCtrl = null
    inflightKey = ''
    features.value = []
    featuresKey.value = ''
    featuresLoading.value = false
    featuresError.value = ''
    stopPlay()
  } finally {
    if (seq === catalogSeq) catalogLoading.value = false
  }
}

async function boot() {
  yearsCtrl = new AbortController()
  let list
  try {
    list = await fetchYears(yearsCtrl.signal)
  } catch (error) {
    if (isAbortError(error)) return
    list = [...FALLBACK_YEARS]
    yearsWarning.value = '年份列表接口暂不可用，已使用默认范围 1949–2026。'
  }
  years.value = list
  const wanted = initialQuery.year
  const chosen = wanted && list.includes(wanted) ? wanted : list[list.length - 1]
  year.value = chosen
  scrubYear.value = chosen
  booted.value = true
  hasBooted = true
  syncUrl()
  await loadCatalog(chosen)
}

function retry() {
  if (catalogError.value || !catalog.value) loadCatalog(year.value)
  else loadFeatures({ force: true })
}

/* ---------- URL 状态 ---------- */

function syncUrl() {
  if (!hasBooted || !year.value || typeof window === 'undefined') return
  const params = new URLSearchParams()
  params.set('year', String(year.value))
  params.set('level', level.value)
  if (level.value !== 'province' && province.value) params.set('province', province.value)
  if (featureId.value) params.set('featureId', featureId.value)
  const next = `${window.location.pathname}?${params.toString()}`
  if (window.location.pathname + window.location.search !== next) {
    window.history.replaceState(window.history.state, '', next)
  }
}

function setYear(value, { fromUrl = false } = {}) {
  const next = Number(value)
  if (!years.value.includes(next)) return
  if (next === year.value) {
    scrubYear.value = next
    return
  }
  year.value = next
  scrubYear.value = next
  featureId.value = ''
  pendingFeatureId = ''
  hoverId.value = ''
  searchOpen.value = false
  if (!fromUrl) syncUrl()
  loadCatalog(next)
}

function setLevel(value) {
  const next = normLevel(value)
  if (next === level.value) return
  level.value = next
  featureId.value = ''
  pendingFeatureId = ''
  hoverId.value = ''
  searchQuery.value = ''
  searchOpen.value = false
  if (next !== 'province') {
    const codes = provinceCodesForLevel(next)
    if (codes.length && !codes.includes(province.value)) {
      province.value = codes.includes(lastProvince.value)
        ? lastProvince.value
        : (codes.includes('110000') ? '110000' : codes[0])
    }
    if (province.value) lastProvince.value = province.value
  }
  syncUrl()
  loadFeatures()
}

function setProvince(code) {
  const next = String(code || '')
  if (!/^\d{6}$/.test(next) || next === province.value) return
  province.value = next
  lastProvince.value = next
  featureId.value = ''
  pendingFeatureId = ''
  hoverId.value = ''
  searchQuery.value = ''
  searchOpen.value = false
  syncUrl()
  loadFeatures()
}

function selectFeature(id, { focus = false } = {}) {
  const next = id == null ? '' : String(id)
  if (!next) {
    clearSelection()
    return
  }
  if (!features.value.some((item) => item.featureId === next)) return
  featureId.value = next
  pendingFeatureId = ''
  syncUrl()
  if (focus) nextTick(() => mapRef.value?.focusOn(next))
}

function clearSelection() {
  if (!featureId.value) return
  featureId.value = ''
  pendingFeatureId = ''
  syncUrl()
}

function onPopState() {
  if (window.location.pathname.replace(/\/+$/, '') !== '/atlas') return
  const query = readQuery()
  const list = years.value
  const nextYear = query.year && list.includes(query.year) ? query.year : year.value
  const yearChanged = nextYear !== year.value
  year.value = nextYear
  scrubYear.value = nextYear
  level.value = query.level
  if (query.level !== 'province' && query.province) {
    province.value = query.province
    lastProvince.value = query.province
  }
  featureId.value = query.featureId
  pendingFeatureId = query.featureId
  hoverId.value = ''
  if (yearChanged || !catalog.value) {
    loadCatalog(nextYear)
    return
  }
  repairProvince()
  const key = `${nextYear}|${level.value}|${level.value === 'province' ? 'all' : province.value}`
  if (key !== featuresKey.value) {
    loadFeatures({ force: true })
  } else if (featureId.value && !features.value.some((item) => item.featureId === featureId.value)) {
    featureId.value = ''
  }
}

/* ---------- 交互 ---------- */

function onGlobalKey(event) {
  if (event.defaultPrevented || event.metaKey || event.ctrlKey || event.altKey) return
  const target = event.target
  const tag = (target && target.tagName) || ''
  if (/^(INPUT|TEXTAREA|SELECT)$/.test(tag) || (target && target.isContentEditable)) return
  if (event.key === '/') {
    event.preventDefault()
    searchInput.value?.focus()
    searchInput.value?.select?.()
  } else if (event.key === 'Escape') {
    if (showNotes.value) showNotes.value = false
    else if (searchOpen.value) searchOpen.value = false
  }
}

const searchResults = computed(() => {
  const query = searchQuery.value.trim()
  if (!query) return []
  const lower = query.toLowerCase()
  const scored = []
  for (const item of features.value) {
    const name = item.name || ''
    const code = item.code || ''
    let score = -1
    if (code === query || item.featureId === query) score = 0
    else if (name === query) score = 1
    else if (name.startsWith(query)) score = 2
    else if (code.startsWith(query)) score = 3
    else if (name.includes(query)) score = 4
    else if (code.includes(query)) score = 5
    else if (item.featureId.toLowerCase().includes(lower)) score = 6
    if (score >= 0) scored.push({ score, item })
  }
  scored.sort((a, b) => {
    if (a.score !== b.score) return a.score - b.score
    const byName = a.item.name.localeCompare(b.item.name, 'zh-Hans-CN')
    if (byName !== 0) return byName
    return a.item.code.localeCompare(b.item.code)
  })
  return scored.slice(0, 30).map((entry) => entry.item)
})

watch(searchQuery, () => {
  searchActive.value = 0
  pendingFeatureId = ''
})

function onSearchInput() {
  searchOpen.value = true
  searchActive.value = 0
}

function onSearchFocus() {
  if (searchQuery.value.trim()) searchOpen.value = true
}

function onSearchBlur() {
  searchOpen.value = false
}

function clearSearch() {
  searchQuery.value = ''
  searchOpen.value = false
  nextTick(() => searchInput.value?.focus())
}

function onSearchKeydown(event) {
  if (event.key === 'ArrowDown') {
    event.preventDefault()
    searchOpen.value = true
    const total = searchResults.value.length
    if (total) searchActive.value = (searchActive.value + 1) % total
  } else if (event.key === 'ArrowUp') {
    event.preventDefault()
    const total = searchResults.value.length
    if (total) searchActive.value = (searchActive.value - 1 + total) % total
  } else if (event.key === 'Enter') {
    event.preventDefault()
    const item = searchResults.value[searchActive.value]
    if (item) selectSearchResult(item)
  } else if (event.key === 'Escape') {
    searchOpen.value = false
    searchInput.value?.blur()
  }
}

function selectSearchResult(item) {
  if (!item) return
  featureId.value = item.featureId
  pendingFeatureId = ''
  searchQuery.value = ''
  searchOpen.value = false
  syncUrl()
  nextTick(() => mapRef.value?.focusOn(item.featureId))
}

function onProvinceSelect(event) {
  setProvince(event.target.value)
}

/* ---------- 时间轴 ---------- */

function commitScrub() {
  if (scrubTimer) {
    clearTimeout(scrubTimer)
    scrubTimer = null
  }
  const target = Number(scrubYear.value)
  if (target && target !== year.value) setYear(target)
}

function onSliderInput(event) {
  const target = years.value[Number(event.target.value)]
  if (!target) return
  scrubYear.value = target
  if (scrubTimer) clearTimeout(scrubTimer)
  scrubTimer = setTimeout(() => {
    scrubTimer = null
    commitScrub()
  }, 260)
}

function onSliderChange() {
  commitScrub()
}

function togglePlay() {
  if (playing.value) {
    stopPlay()
    return
  }
  if (years.value.length < 2) return
  const index = years.value.indexOf(Number(year.value))
  if (index >= years.value.length - 1) setYear(years.value[0])
  playing.value = true
  playTimer = setInterval(() => {
    const current = years.value.indexOf(Number(year.value))
    if (current < 0 || current >= years.value.length - 1) {
      stopPlay()
      return
    }
    setYear(years.value[current + 1])
  }, 900)
}

function stopPlay() {
  playing.value = false
  if (playTimer) {
    clearInterval(playTimer)
    playTimer = null
  }
}

/* ---------- 协作修订叠加 ---------- */

const parsedReviews = computed(() => {
  const list = Array.isArray(reviews.value) ? reviews.value : []
  const out = []
  for (const review of list) {
    if (!review || !proposalFeatureId(review)) continue
    if (review.year && Number(review.year) !== Number(year.value)) continue
    const isGeometry = isGeometryProposal(review)
    out.push({
      ...review,
      featureId: proposalFeatureId(review),
      isGeometry,
      gate: isGeometry ? geometryGate(review) : null
    })
  }
  return out
})

const reviewsById = computed(() => {
  const map = new Map()
  for (const review of parsedReviews.value) {
    if (!map.has(review.featureId)) map.set(review.featureId, [])
    map.get(review.featureId).push(review)
  }
  return map
})

const featureIds = computed(() => new Set(features.value.map((item) => item.featureId)))

const revisionCount = computed(() => {
  let count = 0
  const ids = featureIds.value
  for (const [id, list] of reviewsById.value) {
    if (ids.has(id)) count += list.length
  }
  return count
})

const revisionsActive = computed(() => showRevisions.value && revisionCount.value > 0)
const toggleAvailable = computed(() => !reviewsLoading.value && !reviewsError.value && revisionCount.value > 0)
const revisionTitle = computed(() => {
  if (reviewsLoading.value) return '正在加载协作修订…'
  if (reviewsError.value) return `协作修订暂不可用：${reviewsError.value}`
  if (!revisionCount.value) return '当前范围暂无已接受的协作修订'
  return `叠加已接受的协作修订（${revisionCount.value} 条，琥珀色标记）`
})

function toggleRevision() {
  if (!toggleAvailable.value) return
  showRevisions.value = !showRevisions.value
}

const revisionScene = computed(() => {
  if (!revisionsActive.value) return { items: [], bbox: null, pointCount: 0 }
  const ids = featureIds.value
  const latest = new Map()
  for (const [id, list] of reviewsById.value) {
    if (!ids.has(id)) continue
    for (const review of list) {
      if (review.isGeometry && review.gate && review.gate.applicable) {
        latest.set(id, review.gate.geometry)
      }
    }
  }
  if (!latest.size) return { items: [], bbox: null, pointCount: 0 }
  const synthetic = []
  for (const [id, geometry] of latest) {
    synthetic.push({ featureId: `revision-${id}`, code: '', name: '', level: '', geometry })
  }
  return buildScene(synthetic)
})

const attributeRevisedIds = computed(() => {
  const ids = new Set()
  if (!revisionsActive.value) return ids
  const featureSet = featureIds.value
  for (const [id, list] of reviewsById.value) {
    if (!featureSet.has(id)) continue
    if (list.some((review) => !review.isGeometry)) ids.add(id)
  }
  return ids
})

const nameOverrides = computed(() => {
  if (!revisionsActive.value) return null
  const out = {}
  const featureSet = featureIds.value
  for (const [id, list] of reviewsById.value) {
    if (!featureSet.has(id)) continue
    let name = ''
    for (const review of list) {
      if (!review.isGeometry && /^(name|名称)$/i.test(review.field || '') && typeof review.newValue === 'string' && review.newValue.trim()) {
        name = review.newValue.trim()
      }
    }
    if (name) out[id] = name
  }
  return Object.keys(out).length ? out : null
})

/* ---------- 详情 ---------- */

const FIELD_ALIASES = {
  name: ['name', '名称'],
  code: ['code', '代码', '行政区划代码'],
  kind: ['kind', '类别', '类型'],
  level: ['level', '层级'],
  year: ['year', '年份'],
  provinceName: ['provinceName', 'province_name', '所属省级', '省级名称'],
  provinceCode: ['provinceCode', 'province_code', '省级代码']
}
const FIELD_LABELS = {
  name: '名称',
  code: '代码',
  kind: '类别',
  level: '层级',
  year: '年份',
  provinceName: '所属省级',
  provinceCode: '省级代码',
  province: '省级范围',
  featureId: '要素标识',
  geometry: '几何',
  geom: '几何'
}

function fieldLabel(field) {
  const raw = String(field == null ? '' : field)
  return FIELD_LABELS[raw] || raw || '未命名字段'
}

function formatValue(value) {
  if (value == null) return '—'
  if (typeof value === 'string') {
    if (looksLikeGeometry(value)) return '几何（GeoJSON）'
    return value.length > 160 ? `${value.slice(0, 160)}…` : value
  }
  if (typeof value === 'number' || typeof value === 'boolean') return String(value)
  if (looksLikeGeometry(value)) return '几何（GeoJSON）'
  try {
    const text = JSON.stringify(value)
    return text.length > 120 ? `${text.slice(0, 120)}…` : text
  } catch {
    return String(value)
  }
}

function formatDate(value) {
  const text = String(value || '').trim()
  if (!text) return ''
  const date = new Date(text)
  if (Number.isNaN(date.getTime())) return text.slice(0, 24)
  const pad = (n) => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`
}

function metaLine(review) {
  if (!review) return ''
  return [
    formatDate(review.createdAt),
    review.source ? `来源：${review.source}` : '',
    review.id ? `#${String(review.id).slice(0, 20)}` : ''
  ].filter(Boolean).join(' · ')
}

const featureReviews = computed(() => {
  if (!featureId.value) return []
  return reviewsById.value.get(featureId.value) || []
})

const attributeReviews = computed(() => featureReviews.value.filter((review) => !review.isGeometry))
const geometryReviews = computed(() => featureReviews.value.filter((review) => review.isGeometry))

const geometryStatus = computed(() => geometryReviews.value.map((review) => ({
  id: review.id,
  ok: Boolean(review.gate && review.gate.applicable),
  reason: (review.gate && review.gate.reason) || review.geometryWarning || '几何校验未通过',
  warning: review.geometryWarning || '',
  points: (review.gate && review.gate.points) || 0,
  meta: metaLine(review)
})))

const baseRows = computed(() => {
  const feature = selected.value
  if (!feature) return []
  const props = feature.properties || {}
  const rows = [
    { key: 'code', label: '代码', value: feature.code || '—', field: 'code' },
    { key: 'level', label: '层级', value: LEVEL_LABEL[feature.level] || feature.level || '—', field: 'level' },
    {
      key: 'province',
      label: '所属省级',
      value: feature.level === 'province'
        ? '—'
        : `${feature.provinceName || '—'}${feature.provinceCode ? `（${feature.provinceCode}）` : ''}`,
      field: ''
    },
    { key: 'kind', label: '类别', value: feature.kind || '—', field: 'kind' },
    { key: 'year', label: '数据年份', value: `${feature.year} 年`, field: 'year' }
  ]
  const skip = new Set(['featureId', 'code', 'name', 'level', 'provinceCode', 'provinceName', 'year', 'kind'])
  let extra = 0
  for (const key of Object.keys(props)) {
    if (skip.has(key) || extra >= 6) continue
    const value = props[key]
    if (value == null || typeof value === 'object') continue
    const text = String(value).trim()
    if (!text) continue
    rows.push({
      key: `extra-${key}`,
      label: key,
      value: text.length > 80 ? `${text.slice(0, 80)}…` : text,
      field: key
    })
    extra++
  }
  return rows
})

function revisionMatchesRow(review, row) {
  if (!review || review.isGeometry) return false
  const field = String(review.field || '').trim()
  if (!field) return false
  if (row.key === 'province') return FIELD_ALIASES.provinceName.concat(FIELD_ALIASES.provinceCode).includes(field)
  if (row.key === 'level') return FIELD_ALIASES.level.includes(field)
  if (row.field) return FIELD_ALIASES[row.field]?.includes(field) || field === row.field
  return false
}

const detailRows = computed(() => {
  const rows = baseRows.value
  if (!revisionsActive.value || !attributeReviews.value.length) {
    return rows.map((row) => ({ ...row, revised: false, original: null }))
  }
  return rows.map((row) => {
    let match = null
    for (let i = attributeReviews.value.length - 1; i >= 0; i--) {
      if (revisionMatchesRow(attributeReviews.value[i], row)) {
        match = attributeReviews.value[i]
        break
      }
    }
    if (!match) return { ...row, revised: false, original: null }
    return {
      ...row,
      revised: true,
      original: row.value,
      value: formatValue(match.newValue)
    }
  })
})

const baseName = computed(() => selected.value?.name || '')
const nameRevision = computed(() => {
  if (!revisionsActive.value) return null
  for (let i = featureReviews.value.length - 1; i >= 0; i--) {
    const review = featureReviews.value[i]
    if (!review.isGeometry && /^(name|名称)$/i.test(review.field || '') && typeof review.newValue === 'string' && review.newValue.trim()) {
      return review
    }
  }
  return null
})
const displayName = computed(() => (nameRevision.value ? nameRevision.value.newValue.trim() : baseName.value))

const editHref = computed(() => {
  const feature = selected.value
  const params = new URLSearchParams()
  params.set('year', String(year.value || feature?.year || ''))
  params.set('level', String(feature?.level || level.value))
  const prov = feature?.provinceCode || (feature?.level === 'province' ? feature.code : '') || province.value
  if (prov && /^\d{6}$/.test(String(prov))) params.set('province', String(prov))
  if (feature?.featureId) params.set('featureId', feature.featureId)
  return `/edit/?${params.toString()}`
})

const downloadHref = computed(() => `/download/?year=${encodeURIComponent(String(year.value || ''))}`)
const changesHref = computed(() => `/changes/?${new URLSearchParams({ q: displayName.value }).toString()}`)

const compareToYear = computed(() => {
  const current = Number(year.value) || 2026
  return current < 2026 ? current + 1 : current - 1
})

const compareHref = computed(() => {
  const params = new URLSearchParams()
  const current = Number(year.value) || 2026
  params.set('year', String(current))
  params.set('to', String(compareToYear.value))
  params.set('level', level.value)
  let prov = ''
  if (level.value === 'province') {
    const feature = selected.value
    if (feature && /^\d{6}$/.test(feature.code)) prov = feature.code
    else if (/^\d{6}$/.test(province.value)) prov = province.value
    else prov = '370000'
  } else {
    prov = /^\d{6}$/.test(province.value) ? province.value : '370000'
  }
  params.set('province', prov)
  return `/compare/?${params.toString()}`
})

async function copyLink() {
  if (shareTimer) clearTimeout(shareTimer)
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(window.location.href)
    } else {
      throw new Error('clipboard unavailable')
    }
    shareMessage.value = '链接已复制'
  } catch {
    shareMessage.value = '复制失败，请手动复制地址栏链接'
  }
  shareTimer = setTimeout(() => {
    shareMessage.value = ''
    shareTimer = null
  }, 2200)
}

function onLevelClick(value) {
  setLevel(value)
}

onMounted(() => {
  window.addEventListener('popstate', onPopState)
  window.addEventListener('keydown', onGlobalKey)
  boot()
})

onBeforeUnmount(() => {
  window.removeEventListener('popstate', onPopState)
  window.removeEventListener('keydown', onGlobalKey)
  yearsCtrl?.abort()
  catalogCtrl?.abort()
  featureCtrl?.abort()
  reviewCtrl?.abort()
  stopPlay()
  if (scrubTimer) clearTimeout(scrubTimer)
  if (shareTimer) clearTimeout(shareTimer)
})
</script>

<template>
  <section class="atlas" aria-label="CTAmap 年度地图工作台">
    <!-- 左侧工作栏 -->
    <aside class="rail" aria-label="地图控制">
      <header class="rail__head">
        <p class="rail__eyebrow">CTAmap Atlas</p>
        <h1 class="rail__title">年度地图</h1>
        <p class="rail__sub">1949—2026 · 逐年行政区划</p>
      </header>

      <div class="rail__group rail__group--level">
        <span class="rail__label">层级</span>
        <div class="seg" role="group" aria-label="行政层级">
          <button
            v-for="item in LEVELS"
            :key="item.key"
            type="button"
            class="seg__btn"
            :class="{ 'is-active': level === item.key }"
            :aria-pressed="level === item.key"
            @click="onLevelClick(item.key)"
          >
            {{ item.label }}
            <span v-if="levelCount(item.key) != null" class="seg__count">{{ levelCount(item.key) }}</span>
          </button>
        </div>
      </div>

      <div v-if="level !== 'province'" class="rail__group rail__group--province">
        <label class="rail__label" for="atlas-province">省级范围</label>
        <div class="select-wrap">
          <select
            id="atlas-province"
            class="select"
            :value="province"
            :disabled="!provinceOptions.length"
            @change="onProvinceSelect"
          >
            <option v-if="!provinceOptions.length" value="">暂无可选省份</option>
            <option v-for="option in provinceOptions" :key="option.code" :value="option.code">
              {{ option.name }}（{{ option.code }}）
            </option>
          </select>
        </div>
      </div>

      <div class="rail__group rail__group--search">
        <label class="rail__label" for="atlas-search">检索当前图层</label>
        <div ref="searchWrap" class="search">
          <svg class="search__icon" viewBox="0 0 16 16" fill="none" aria-hidden="true">
            <circle cx="7" cy="7" r="4.6" stroke="currentColor" stroke-width="1.4" />
            <path d="M10.6 10.6 14 14" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" />
          </svg>
          <input
            id="atlas-search"
            ref="searchInput"
            v-model="searchQuery"
            class="search__input"
            type="text"
            maxlength="48"
            autocomplete="off"
            spellcheck="false"
            placeholder="名称或代码"
            role="combobox"
            aria-autocomplete="list"
            aria-controls="atlas-search-results"
            :aria-expanded="searchOpen && Boolean(searchQuery.trim())"
            @input="onSearchInput"
            @focus="onSearchFocus"
            @blur="onSearchBlur"
            @keydown="onSearchKeydown"
          />
          <button
            v-if="searchQuery"
            type="button"
            class="search__clear"
            aria-label="清空检索"
            @mousedown.prevent
            @click="clearSearch"
          >×</button>
          <div
            v-if="searchOpen && searchQuery.trim()"
            id="atlas-search-results"
            class="search__panel"
            role="listbox"
          >
            <p v-if="loading" class="search__empty">正在加载当前图层…</p>
            <p v-else-if="!searchResults.length" class="search__empty">未找到匹配的区划</p>
            <button
              v-for="(item, index) in searchResults"
              :key="item.featureId"
              type="button"
              class="search__item"
              :class="{ 'is-active': index === searchActive }"
              role="option"
              :aria-selected="index === searchActive"
              @mousedown.prevent
              @mouseenter="searchActive = index"
              @click="selectSearchResult(item)"
            >
              <span class="search__name">{{ item.name || item.code }}</span>
              <span class="search__meta">{{ item.code }}<template v-if="item.kind"> · {{ item.kind }}</template></span>
            </button>
          </div>
        </div>
      </div>

      <div class="rail__utils">
        <RegionExport
          :year="year || ''"
          :level="level"
          :province="activeProvince"
          :feature-id="selectedId"
        />
        <a class="rail__link" :href="compareHref" :title="`与 ${compareToYear} 年双年对比`" :aria-label="`与 ${compareToYear} 年双年对比`">双年对比</a>
      </div>

      <div class="rail__legend" aria-hidden="true">
        <span class="legend__item"><i class="legend__swatch legend__swatch--original"></i>原始几何</span>
        <span v-if="revisionsActive" class="legend__item"><i class="legend__swatch legend__swatch--local"></i>协作修订</span>
      </div>

      <div v-if="yearsWarning" class="rail__warn">{{ yearsWarning }}</div>

      <div v-if="notes.length" class="rail__notes">
        <p class="rail__notice">非官方研究边界，仅供学术研究。</p>
        <p v-if="notes.length > 1" class="rail__notice-labels">
          {{ notes.filter(note => note.key !== 'boundary').map(note => note.label).join(' · ') }}
        </p>
        <details>
          <summary>
            <span>数据说明与使用限制</span>
            <small>{{ notes.length }} 项</small>
          </summary>
          <div class="rail__notes-body">
            <p v-for="note in notes" :key="note.key" class="note">
              <b>{{ note.label }}</b>{{ note.text }}
            </p>
          </div>
        </details>
      </div>
    </aside>

    <!-- 地图舞台 -->
    <div class="stage" :class="{ 'has-detail': Boolean(selected) }">
      <MapCanvas
        ref="mapRef"
        :items="items"
        :bbox="scene.bbox"
        :fit-key="featuresKey"
        :selected-id="featureId"
        :hover-id="hoverId"
        :show-revisions="revisionsActive"
        :revision-items="revisionScene.items"
        :revised-ids="attributeRevisedIds"
        :name-overrides="nameOverrides"
        @select="selectFeature"
        @hover="hoverId = $event"
      />

      <div v-if="loading" class="stage__progress" aria-hidden="true"><i></i></div>

      <div class="stage__year" aria-live="polite">
        <span class="stage__year-num">{{ year || '—' }}</span>
        <div class="stage__year-meta">
          <span class="stage__year-unit">年 · {{ levelLabel }}</span>
          <span class="stage__year-sub">
            <template v-if="loading">加载中…</template>
            <template v-else>{{ features.length }} 个单元</template>
          </span>
          <span v-if="catalog?.inherited" class="tag tag--amber">继承自 {{ catalog.sourceYear ?? '—' }} 年</span>
        </div>
      </div>

      <div class="tools" role="toolbar" aria-label="地图工具">
        <div class="tools__group">
          <button type="button" class="tool" title="放大" aria-label="放大地图" @click="mapRef?.zoomIn()">
            <svg viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M8 3v10M3 8h10" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" /></svg>
          </button>
          <button type="button" class="tool" title="缩小" aria-label="缩小地图" @click="mapRef?.zoomOut()">
            <svg viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M3 8h10" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" /></svg>
          </button>
          <button type="button" class="tool" title="复位全图" aria-label="复位全图" @click="mapRef?.fit()">
            <svg viewBox="0 0 16 16" fill="none" aria-hidden="true">
              <path d="M2.6 6V2.6H6M10 2.6h3.4V6M13.4 10v3.4H10M6 13.4H2.6V10" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" />
            </svg>
          </button>
        </div>
        <button
          type="button"
          class="tool tool--switch"
          :class="{ 'is-on': revisionsActive }"
          :disabled="!toggleAvailable"
          :aria-pressed="revisionsActive"
          :title="revisionTitle"
          @click="toggleRevision"
        >
          <svg viewBox="0 0 16 16" fill="none" aria-hidden="true">
            <path d="M2.4 8h11.2" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-dasharray="3 2.4" />
            <circle cx="8" cy="8" r="2.4" fill="currentColor" />
          </svg>
          <span class="tool__label">协作修订</span>
          <span v-if="revisionCount" class="tool__count">{{ revisionCount }}</span>
          <span class="switch" aria-hidden="true"><i></i></span>
        </button>
        <button
          type="button"
          class="tool"
          :class="{ 'is-on': showNotes }"
          :aria-expanded="showNotes"
          title="数据与使用说明"
          aria-label="数据与使用说明"
          @click="showNotes = !showNotes"
        >
          <svg viewBox="0 0 16 16" fill="none" aria-hidden="true">
            <circle cx="8" cy="8" r="6" stroke="currentColor" stroke-width="1.4" />
            <path d="M8 7.2v3.6" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" />
            <circle cx="8" cy="5" r="0.85" fill="currentColor" />
          </svg>
          <span class="tool__label">说明</span>
        </button>
        <button
          type="button"
          class="tool"
          title="复制当前链接"
          aria-label="复制当前页面链接"
          @click="copyLink"
        >
          <svg viewBox="0 0 16 16" fill="none" aria-hidden="true">
            <path d="M6.6 9.4a3 3 0 0 0 4.2 0l1.8-1.8a3 3 0 0 0-4.2-4.2l-.8.8" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" />
            <path d="M9.4 6.6a3 3 0 0 0-4.2 0L3.4 8.4a3 3 0 0 0 4.2 4.2l.8-.8" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" />
          </svg>
          <span class="tool__label">分享</span>
        </button>
      </div>

      <Transition name="fade">
        <div v-if="shareMessage" class="toast" role="status" aria-live="polite">{{ shareMessage }}</div>
      </Transition>

      <div v-if="loading && !features.length && !emptyState" class="stage__loading" role="status" aria-live="polite">
        <span class="spinner" aria-hidden="true"></span>
        <span>正在加载 {{ year || '' }} 年{{ levelLabel }}数据…</span>
      </div>

      <div v-if="emptyState" class="stage__state" :class="`stage__state--${emptyState.kind}`" role="status">
        <svg class="stage__state-icon" viewBox="0 0 48 48" fill="none" aria-hidden="true">
          <path d="M8 13.5 18 9l12 5 10-4.5v24L30 38l-12-5-10 4.5z" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round" />
          <path d="M18 9v24M30 14v24" stroke="currentColor" stroke-width="1.3" opacity="0.55" />
        </svg>
        <h3>{{ emptyState.title }}</h3>
        <p>{{ emptyState.text }}</p>
        <button v-if="emptyState.canRetry" type="button" class="state__btn" @click="retry">重试</button>
      </div>

      <!-- 数据说明面板 -->
      <div v-if="showNotes" class="info-backdrop" @click="showNotes = false"></div>
      <Transition name="fade">
        <section v-if="showNotes" class="info" role="dialog" aria-label="数据与使用说明">
          <header class="info__head">
            <h3>数据与使用说明</h3>
            <button type="button" class="info__close" aria-label="关闭说明" @click="showNotes = false">×</button>
          </header>
          <div class="info__body">
            <p v-if="yearsWarning" class="info__note info__note--warn">{{ yearsWarning }}</p>
            <p v-for="note in notes" :key="note.key" class="info__note">
              <b>{{ note.label }}</b>{{ note.text }}
            </p>
            <p class="info__note">
              <b>协作修订</b>地图主体为 CTAmap 原始研究数据；开启“协作修订”后，已接受的修订以琥珀色标记或虚线叠加显示。修订为本站协作修订，并非原始研究数据，也未经同行评议。
            </p>
            <p v-if="reviewsError" class="info__note info__note--warn">
              <b>协作修订</b>{{ reviewsError }}（地图主体仍可正常查看）
            </p>
            <p v-else-if="reviewsLoading" class="info__note">
              <b>协作修订</b>正在加载已接受的协作修订…
            </p>
            <div class="info__keys" aria-hidden="true">
              <span><kbd>/</kbd> 检索</span>
              <span><kbd>+</kbd><kbd>−</kbd> 缩放</span>
              <span><kbd>0</kbd> 复位</span>
              <span><kbd>Esc</kbd> 取消选择</span>
            </div>
          </div>
        </section>
      </Transition>

      <!-- 底部时间轴 -->
      <div class="timeline" :class="{ 'is-playing': playing }">
        <button
          type="button"
          class="timeline__play"
          :aria-label="playing ? '暂停年份播放' : '播放年份变化'"
          :title="playing ? '暂停' : '逐年播放'"
          :disabled="years.length < 2"
          @click="togglePlay"
        >
          <svg v-if="!playing" viewBox="0 0 16 16" aria-hidden="true"><path d="M4.8 2.9v10.2L13 8z" fill="currentColor" /></svg>
          <svg v-else viewBox="0 0 16 16" aria-hidden="true"><rect x="3.6" y="2.9" width="3.1" height="10.2" rx="0.6" fill="currentColor" /><rect x="9.3" y="2.9" width="3.1" height="10.2" rx="0.6" fill="currentColor" /></svg>
        </button>
        <div class="timeline__main">
          <div class="timeline__slider-wrap">
            <input
              class="timeline__range"
              type="range"
              min="0"
              :max="Math.max(0, years.length - 1)"
              step="1"
              :value="sliderIndex"
              :disabled="years.length < 2"
              :style="{ '--pct': `${yearPct}%` }"
              aria-label="选择年份"
              :aria-valuetext="`${scrubYear || year || ''} 年`"
              @input="onSliderInput"
              @change="onSliderChange"
            />
            <div class="timeline__ticks" aria-hidden="true">
              <span
                v-for="tick in ticks"
                :key="tick.year"
                :class="{ 'is-current': tick.year === year }"
                :style="{ left: `${tick.pct}%` }"
              >{{ tick.year }}</span>
            </div>
          </div>
        </div>
        <span class="timeline__now" aria-hidden="true">{{ scrubYear || year || '—' }}<small>年</small></span>
      </div>

      <!-- 要素详情抽屉 -->
      <Transition name="drawer">
        <aside v-if="selected" class="detail" aria-label="区划详情">
          <header class="detail__head">
            <span class="detail__crumb">{{ levelLabel }} <i>/</i> {{ year }} 年</span>
            <button type="button" class="detail__close" aria-label="关闭详情" @click="clearSelection">×</button>
          </header>

          <div class="detail__scroll">
            <div class="detail__title">
              <h2>{{ displayName || selected.code || selected.featureId }}</h2>
              <span v-if="nameRevision" class="tag tag--amber">协作修订</span>
            </div>
            <p v-if="nameRevision" class="detail__orig-name">原始名称：{{ baseName }}</p>
            <a v-if="displayName" class="detail__changes" :href="changesHref" :title="`查看 ${displayName} 历年变更`">
              <svg viewBox="0 0 16 16" fill="none" aria-hidden="true">
                <path d="M2.5 4.5h8M2.5 8h6M2.5 11.5h4" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" />
                <path d="M10.5 7.5v4m0 0-1.7-1.7m1.7 1.7 1.7-1.7" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" />
              </svg>
              <span>查历年变更</span>
            </a>
            <p class="detail__sub">
              <code>{{ selected.code || selected.featureId }}</code>
              <span v-if="selected.kind" class="detail__kind">{{ selected.kind }}</span>
            </p>

            <div
              class="prov"
              :class="revisionsActive && featureReviews.length ? 'prov--local' : 'prov--raw'"
            >
              <span class="prov__dot" aria-hidden="true"></span>
              <div class="prov__text">
                <template v-if="revisionsActive && featureReviews.length">
                  <strong>包含协作修订 · 非原始研究数据</strong>
                  <small>原始字段与几何仍保留，协作修订内容单独标示</small>
                </template>
                <template v-else>
                  <strong>原始研究数据 · CTAmap {{ selected.year }} 年</strong>
                  <small v-if="catalog?.inherited">该年数据继承自 {{ catalog.sourceYear ?? '—' }} 年</small>
                  <small v-else-if="featureReviews.length">该要素有 {{ featureReviews.length }} 条协作修订，当前未叠加</small>
                  <small v-else>来自原始研究数据，未经协作修订</small>
                </template>
                <small v-if="selectedIslandRevision" class="prov__island">含内伶仃岛归属修正（广东省）</small>
              </div>
            </div>

            <dl class="facts">
              <div
                v-for="row in detailRows"
                :key="row.key"
                class="fact"
                :class="{ 'fact--revised': row.revised }"
              >
                <dt>{{ row.label }}</dt>
                <dd>
                  <span class="fact__value">{{ row.value }}</span>
                  <em v-if="row.revised" class="tag tag--amber">协作修订</em>
                  <small v-if="row.revised && row.original != null" class="fact__old">原始：{{ row.original }}</small>
                </dd>
              </div>
            </dl>

            <p v-if="!revisionsActive && featureReviews.length" class="detail__hint">
              此要素有 {{ featureReviews.length }} 条已接受的协作修订，可在工具栏开启“协作修订”叠加查看。
            </p>
            <p v-if="reviewsError && !revisionsActive" class="detail__hint detail__hint--warn">
              协作修订暂不可用，以上仅显示原始研究数据。
            </p>

            <template v-if="revisionsActive">
              <section v-if="geometryStatus.length" class="revisions">
                <h3 class="revisions__title">几何修订 <small>协作修订</small></h3>
                <div v-for="item in geometryStatus" :key="item.id" class="rev">
                  <p class="rev__field">
                    <span>geometry</span>
                    <em class="tag" :class="item.ok ? 'tag--amber' : 'tag--warn'">{{ item.ok ? '已校验并叠加' : '未叠加' }}</em>
                  </p>
                  <p v-if="item.ok" class="rev__line">
                    已通过本地安全校验（{{ item.points }} 个顶点），以琥珀色虚线叠加；原始几何保持不变。
                  </p>
                  <p v-else class="rev__line rev__line--warn">{{ item.reason }}</p>
                  <p v-if="item.ok && item.warning" class="rev__line rev__line--warn">后端提示：{{ item.warning }}</p>
                  <p class="rev__meta">{{ item.meta }}</p>
                </div>
              </section>

              <section v-if="attributeReviews.length" class="revisions">
                <h3 class="revisions__title">属性修订 <small>协作修订</small></h3>
                <p class="revisions__disclaimer">以下内容来自本站已接受的协作修订提案，并非 CTAmap 原始研究数据。</p>
                <article v-for="review in attributeReviews" :key="review.id" class="rev">
                  <p class="rev__field">
                    <span>{{ fieldLabel(review.field) }}</span>
                    <code>{{ review.field }}</code>
                  </p>
                  <p class="rev__line">
                    <span class="rev__old">{{ formatValue(review.oldValue) }}</span>
                    <span class="rev__arrow" aria-hidden="true">→</span>
                    <span class="rev__new">{{ formatValue(review.newValue) }}</span>
                  </p>
                  <p v-if="review.reason" class="rev__reason">{{ review.reason }}</p>
                  <p class="rev__meta">{{ metaLine(review) }}</p>
                </article>
              </section>

              <p v-if="featureReviews.length" class="detail__foot-note">
                未标注“协作修订”的字段与几何均为 CTAmap 原始研究数据。
              </p>
            </template>
          </div>

          <footer class="detail__actions">
            <a class="btn btn--primary" :href="editHref">协作修订</a>
            <a class="btn" :href="downloadHref">数据下载</a>
            <button type="button" class="btn btn--quiet" title="复制当前页面链接" @click="copyLink">复制链接</button>
          </footer>
        </aside>
      </Transition>
    </div>
  </section>
</template>

<style scoped>
/* ---------- 工作台骨架 ---------- */
.atlas {
  --rail-w: 268px;
  --detail-w: 340px;
  position: relative;
  display: grid;
  grid-template-columns: var(--rail-w) minmax(0, 1fr);
  height: calc(100dvh - var(--header-h, 72px));
  min-height: 560px;
  overflow: hidden;
  background: var(--paper, #faf9f5);
  color: var(--ink, #142f40);
  font-family: var(--font-sans, "Inter", "PingFang SC", "Microsoft YaHei", sans-serif);
}

.rail {
  display: flex;
  flex-direction: column;
  gap: 16px;
  min-height: 0;
  padding: 20px 18px 14px;
  overflow-y: auto;
  background: linear-gradient(180deg, #f7f5ef 0%, #f4f1e9 100%);
  border-right: 1px solid var(--line, #e3ded2);
  scrollbar-width: thin;
}

.rail__head {
  padding-bottom: 2px;
}

.rail__eyebrow {
  margin: 0 0 4px;
  font-size: 10px;
  font-weight: 700;
  letter-spacing: 0.22em;
  text-transform: uppercase;
  color: var(--teal-deep, #05635e);
}

.rail__title {
  margin: 0;
  font-family: var(--font-serif, Georgia, serif);
  font-size: 25px;
  font-weight: 600;
  line-height: 1.15;
  letter-spacing: 0.01em;
}

.rail__sub {
  margin: 5px 0 0;
  font-size: 11.5px;
  color: var(--ink-muted, #6b7f8a);
  letter-spacing: 0.02em;
}

.rail__group {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.rail__label {
  font-size: 10.5px;
  font-weight: 600;
  letter-spacing: 0.14em;
  color: var(--ink-muted, #6b7f8a);
}

.seg {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 2px;
  padding: 3px;
  border-radius: 6px;
  background: rgba(20, 47, 64, 0.06);
}

.seg__btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
  height: 31px;
  padding: 0 4px;
  border: 0;
  border-radius: 4px;
  background: transparent;
  color: var(--ink-soft, #3c5766);
  font: inherit;
  font-size: 13px;
  cursor: pointer;
  white-space: nowrap;
  transition: background-color 0.15s ease, color 0.15s ease, box-shadow 0.15s ease;
}

.seg__btn:hover {
  color: var(--ink, #142f40);
}

.seg__btn.is-active {
  background: #fffdf8;
  color: var(--ink, #142f40);
  font-weight: 600;
  box-shadow: 0 1px 3px rgba(20, 47, 64, 0.1);
}

.seg__count {
  font-family: var(--font-mono, monospace);
  font-size: 9.5px;
  font-weight: 400;
  color: var(--ink-muted, #6b7f8a);
}

.seg__btn.is-active .seg__count {
  color: var(--teal-deep, #05635e);
}

.select-wrap {
  position: relative;
}

.select-wrap::after {
  content: "";
  position: absolute;
  top: 50%;
  right: 12px;
  width: 6px;
  height: 6px;
  border-right: 1.4px solid var(--ink-soft, #3c5766);
  border-bottom: 1.4px solid var(--ink-soft, #3c5766);
  transform: translateY(-70%) rotate(45deg);
  pointer-events: none;
}

.select {
  width: 100%;
  height: 36px;
  padding: 0 30px 0 10px;
  border: 1px solid var(--line-strong, #cfc7b6);
  border-radius: 5px;
  background: #fffdf8;
  color: var(--ink, #142f40);
  font: inherit;
  font-size: 13px;
  appearance: none;
  -webkit-appearance: none;
  cursor: pointer;
}

.select:focus-visible {
  outline: 2px solid var(--teal, #087f78);
  outline-offset: 1px;
}

.select:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

.search {
  position: relative;
}

.search__icon {
  position: absolute;
  left: 10px;
  top: 50%;
  width: 14px;
  height: 14px;
  transform: translateY(-50%);
  color: var(--ink-muted, #6b7f8a);
  pointer-events: none;
}

.search__input {
  width: 100%;
  height: 36px;
  padding: 0 30px 0 32px;
  border: 1px solid var(--line-strong, #cfc7b6);
  border-radius: 5px;
  background: #fffdf8;
  color: var(--ink, #142f40);
  font: inherit;
  font-size: 13px;
  outline: none;
  transition: border-color 0.15s ease, box-shadow 0.15s ease;
}

.search__input::placeholder {
  color: #93a0a6;
}

.search__input:focus {
  border-color: var(--teal, #087f78);
  box-shadow: 0 0 0 3px rgba(8, 127, 120, 0.12);
}

.search__clear {
  position: absolute;
  top: 50%;
  right: 5px;
  display: grid;
  place-items: center;
  width: 24px;
  height: 24px;
  transform: translateY(-50%);
  border: 0;
  border-radius: 50%;
  background: transparent;
  color: var(--ink-muted, #6b7f8a);
  font-size: 17px;
  line-height: 1;
  cursor: pointer;
}

.search__clear:hover {
  background: rgba(20, 47, 64, 0.07);
  color: var(--ink, #142f40);
}

.search__panel {
  position: absolute;
  top: calc(100% + 5px);
  left: 0;
  right: 0;
  z-index: 40;
  max-height: 246px;
  padding: 4px;
  overflow-y: auto;
  border: 1px solid var(--line-strong, #cfc7b6);
  border-radius: 6px;
  background: #fffdf8;
  box-shadow: 0 12px 30px rgba(20, 47, 64, 0.14);
}

.search__empty {
  padding: 10px 8px;
  font-size: 12px;
  color: var(--ink-muted, #6b7f8a);
}

.search__item {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  width: 100%;
  padding: 6px 8px;
  border: 0;
  border-radius: 4px;
  background: transparent;
  color: inherit;
  font: inherit;
  text-align: left;
  cursor: pointer;
}

.search__item.is-active,
.search__item:hover {
  background: rgba(8, 127, 120, 0.09);
}

.search__name {
  font-size: 13px;
  color: var(--ink, #142f40);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.search__meta {
  flex-shrink: 0;
  font-family: var(--font-mono, monospace);
  font-size: 9.5px;
  color: var(--ink-muted, #6b7f8a);
}

.rail__utils {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px 12px;
}

.rail__utils :deep(.re-trigger) {
  padding: 7px 11px;
  border-radius: 5px;
  font-size: 12.5px;
  line-height: 1.25;
}

.rail__link {
  display: inline-flex;
  align-items: center;
  height: 32px;
  padding: 0 2px;
  font-size: 12.5px;
  font-weight: 600;
  color: var(--teal-deep, #05635e);
  text-decoration: underline;
  text-decoration-color: rgba(8, 127, 120, 0.35);
  text-underline-offset: 4px;
}

.rail__link:hover {
  color: var(--teal, #087f78);
  text-decoration-color: currentColor;
}

.rail__legend {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 14px;
  padding-top: 2px;
  font-size: 11px;
  color: var(--ink-muted, #6b7f8a);
}

.legend__item {
  display: inline-flex;
  align-items: center;
  gap: 5px;
}

.legend__swatch {
  display: inline-block;
  width: 13px;
  height: 10px;
  border-radius: 2px;
}

.legend__swatch--original {
  background: #e7e0d1;
  border: 1px solid #cfc7b6;
}

.legend__swatch--local {
  background: rgba(188, 120, 26, 0.12);
  border: 1.5px dashed #b87318;
}

.rail__warn {
  padding: 7px 9px;
  border-left: 2px solid #b87318;
  background: rgba(184, 115, 24, 0.08);
  font-size: 11px;
  line-height: 1.55;
  color: #7c4d0d;
}

.rail__notes {
  margin-top: auto;
  padding-top: 4px;
  border-top: 1px solid var(--line, #e3ded2);
  font-size: 11px;
}

.rail__notice,
.rail__notice-labels {
  margin: 4px 2px 0;
  font-size: 11px;
  line-height: 1.5;
  color: var(--ink-soft, #3c5766);
}

.rail__notice-labels {
  color: var(--teal-deep, #05635e);
}

.rail__notes summary {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  min-height: 32px;
  padding: 5px 2px;
  border-radius: 4px;
  color: var(--ink-soft, #3c5766);
  font-size: 11.5px;
  font-weight: 600;
  cursor: pointer;
  list-style: none;
}

.rail__notes summary::-webkit-details-marker {
  display: none;
}

.rail__notes summary::before {
  content: "＋";
  flex-shrink: 0;
  color: var(--teal-deep, #05635e);
  font-weight: 700;
}

.rail__notes details[open] summary::before {
  content: "－";
}

.rail__notes summary span {
  flex: 1;
}

.rail__notes summary small {
  flex-shrink: 0;
  font-size: 9.5px;
  font-weight: 400;
  color: var(--ink-muted, #6b7f8a);
}

.rail__notes summary:hover {
  color: var(--teal-deep, #05635e);
}

.rail__notes summary:focus-visible {
  outline: 2px solid var(--teal, #087f78);
  outline-offset: 1px;
}

.rail__notes-body {
  display: flex;
  flex-direction: column;
  gap: 7px;
  padding: 5px 2px 4px;
}

.note {
  margin: 0;
  font-size: 11px;
  line-height: 1.62;
  color: var(--ink-muted, #6b7f8a);
}

.note b {
  display: inline-block;
  margin-right: 6px;
  padding: 0 4px;
  border-radius: 2px;
  background: rgba(20, 47, 64, 0.06);
  color: var(--ink-soft, #3c5766);
  font-weight: 600;
  font-size: 10px;
  letter-spacing: 0.04em;
}

/* ---------- 地图舞台 ---------- */
.stage {
  --detail-offset: 0px;
  position: relative;
  min-width: 0;
  min-height: 0;
  overflow: hidden;
  background: var(--paper, #faf9f5);
}

/* 详情抽屉打开时，地图与浮层整体让出右侧宽度，避免遮挡已选要素与工具 */
.stage.has-detail {
  --detail-offset: var(--detail-w);
}

.stage.has-detail :deep(.map) {
  right: var(--detail-offset);
}

.stage.has-detail .tools,
.stage.has-detail .timeline,
.stage.has-detail .toast {
  right: calc(var(--detail-offset) + 16px);
}

.stage.has-detail .info {
  right: calc(var(--detail-offset) + 16px);
}

.stage__progress {
  position: absolute;
  top: 0;
  left: 0;
  right: 0;
  z-index: 20;
  height: 2px;
  overflow: hidden;
  background: rgba(8, 127, 120, 0.1);
  pointer-events: none;
}

.stage__progress i {
  display: block;
  width: 32%;
  height: 100%;
  background: var(--teal, #087f78);
  animation: atlas-progress 1.05s ease-in-out infinite;
}

@keyframes atlas-progress {
  0% { transform: translateX(-110%); }
  100% { transform: translateX(340%); }
}

.stage__year {
  position: absolute;
  top: 16px;
  left: 16px;
  z-index: 10;
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 8px 14px 9px;
  border: 1px solid rgba(207, 199, 182, 0.75);
  border-radius: 8px;
  background: rgba(250, 249, 245, 0.86);
  backdrop-filter: blur(8px) saturate(130%);
  box-shadow: 0 1px 2px rgba(20, 47, 64, 0.04);
  pointer-events: none;
}

.stage__year-num {
  font-family: var(--font-serif, Georgia, serif);
  font-size: 38px;
  font-weight: 600;
  line-height: 0.95;
  letter-spacing: -0.015em;
  color: var(--ink, #142f40);
  font-variant-numeric: tabular-nums;
}

.stage__year-meta {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding-left: 10px;
  border-left: 1px solid var(--line-strong, #cfc7b6);
}

.stage__year-unit {
  font-size: 12px;
  font-weight: 600;
  color: var(--ink-soft, #3c5766);
  white-space: nowrap;
}

.stage__year-sub {
  font-size: 10.5px;
  color: var(--ink-muted, #6b7f8a);
  white-space: nowrap;
}

.tag {
  display: inline-flex;
  align-items: center;
  align-self: flex-start;
  padding: 1px 6px;
  border-radius: 3px;
  font-style: normal;
  font-size: 10px;
  font-weight: 600;
  letter-spacing: 0.02em;
  line-height: 1.5;
  white-space: nowrap;
}

.tag--amber {
  background: rgba(188, 120, 26, 0.13);
  color: #85500e;
}

.tag--warn {
  background: rgba(176, 58, 46, 0.1);
  color: #94352a;
}

.tag--inherit {
  background: rgba(8, 127, 120, 0.1);
  color: var(--teal-deep, #05635e);
}

/* 工具栏 */
.tools {
  position: absolute;
  top: 16px;
  right: 16px;
  z-index: 12;
  display: flex;
  align-items: center;
  gap: 6px;
}

.tools__group {
  display: flex;
  overflow: hidden;
  border: 1px solid rgba(207, 199, 182, 0.8);
  border-radius: 6px;
  background: rgba(250, 249, 245, 0.88);
  backdrop-filter: blur(8px);
}

.tools__group .tool {
  border: 0;
  border-right: 1px solid rgba(207, 199, 182, 0.65);
  border-radius: 0;
  background: transparent;
  backdrop-filter: none;
}

.tools__group .tool:last-child {
  border-right: 0;
}

.tool {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  height: 34px;
  min-width: 34px;
  padding: 0 8px;
  border: 1px solid rgba(207, 199, 182, 0.8);
  border-radius: 6px;
  background: rgba(250, 249, 245, 0.88);
  backdrop-filter: blur(8px);
  color: var(--ink-soft, #3c5766);
  font: inherit;
  font-size: 12px;
  cursor: pointer;
  transition: background-color 0.15s ease, color 0.15s ease, border-color 0.15s ease;
  white-space: nowrap;
}

.tool svg {
  width: 15px;
  height: 15px;
  flex-shrink: 0;
}

.tool:hover:not(:disabled) {
  background: #fffdf8;
  color: var(--ink, #142f40);
}

.tool.is-on {
  color: var(--teal-deep, #05635e);
  border-color: rgba(8, 127, 120, 0.45);
  background: rgba(235, 247, 244, 0.95);
}

.tool:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}

.tool__label {
  line-height: 1;
}

.tool__count {
  font-family: var(--font-mono, monospace);
  font-size: 10px;
  opacity: 0.85;
}

.tool--switch {
  padding-right: 9px;
}

.switch {
  position: relative;
  display: inline-block;
  width: 24px;
  height: 13px;
  border-radius: 8px;
  background: rgba(20, 47, 64, 0.2);
  transition: background-color 0.15s ease;
}

.switch i {
  position: absolute;
  top: 2px;
  left: 2px;
  width: 9px;
  height: 9px;
  border-radius: 50%;
  background: #fff;
  transition: transform 0.15s ease;
}

.tool--switch.is-on .switch {
  background: #b87318;
}

.tool--switch.is-on .switch i {
  transform: translateX(11px);
}

.toast {
  position: absolute;
  top: 62px;
  right: 16px;
  z-index: 18;
  padding: 6px 11px;
  border-radius: 5px;
  background: rgba(20, 47, 64, 0.88);
  color: #faf9f5;
  font-size: 12px;
  pointer-events: none;
}

/* 状态覆盖 */
.stage__loading {
  position: absolute;
  inset: 0;
  z-index: 9;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
  color: var(--ink-soft, #3c5766);
  font-size: 13px;
  pointer-events: none;
}

.spinner {
  width: 22px;
  height: 22px;
  border: 2px solid rgba(8, 127, 120, 0.2);
  border-top-color: var(--teal, #087f78);
  border-radius: 50%;
  animation: atlas-spin 0.8s linear infinite;
}

@keyframes atlas-spin {
  to { transform: rotate(360deg); }
}

.stage__state {
  position: absolute;
  top: 50%;
  left: 50%;
  z-index: 9;
  width: min(360px, 82%);
  transform: translate(-50%, -54%);
  text-align: center;
  color: var(--ink-soft, #3c5766);
}

.stage__state-icon {
  width: 46px;
  height: 46px;
  margin: 0 auto 10px;
  color: #a9b4b4;
}

.stage__state--error .stage__state-icon {
  color: #c28a52;
}

.stage__state h3 {
  margin: 0 0 6px;
  font-family: var(--font-serif, Georgia, serif);
  font-size: 19px;
  font-weight: 600;
  color: var(--ink, #142f40);
}

.stage__state p {
  margin: 0;
  font-size: 12.5px;
  line-height: 1.7;
  color: var(--ink-muted, #6b7f8a);
}

.state__btn {
  margin-top: 14px;
  height: 34px;
  padding: 0 16px;
  border: 1px solid var(--teal, #087f78);
  border-radius: 5px;
  background: var(--teal, #087f78);
  color: #fff;
  font: inherit;
  font-size: 12.5px;
  cursor: pointer;
}

.state__btn:hover {
  background: var(--teal-deep, #05635e);
}

/* 说明面板 */
.info-backdrop {
  position: absolute;
  inset: 0;
  z-index: 14;
  background: rgba(20, 47, 64, 0.04);
}

.info {
  position: absolute;
  top: 62px;
  right: 16px;
  z-index: 15;
  display: flex;
  flex-direction: column;
  width: min(366px, calc(100% - var(--detail-offset, 0px) - 32px));
  max-height: calc(100% - 146px);
  border: 1px solid var(--line-strong, #cfc7b6);
  border-radius: 8px;
  background: var(--paper, #faf9f5);
  box-shadow: 0 16px 42px rgba(20, 47, 64, 0.16);
  overflow: hidden;
}

.info__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 13px 16px 10px;
  border-bottom: 1px solid var(--line, #e3ded2);
}

.info__head h3 {
  margin: 0;
  font-family: var(--font-serif, Georgia, serif);
  font-size: 16px;
  font-weight: 600;
}

.info__close {
  display: grid;
  place-items: center;
  width: 26px;
  height: 26px;
  border: 0;
  border-radius: 50%;
  background: transparent;
  color: var(--ink-muted, #6b7f8a);
  font-size: 19px;
  line-height: 1;
  cursor: pointer;
}

.info__close:hover {
  background: rgba(20, 47, 64, 0.07);
  color: var(--ink, #142f40);
}

.info__body {
  padding: 12px 16px 14px;
  overflow-y: auto;
}

.info__note {
  margin: 0 0 9px;
  font-size: 12px;
  line-height: 1.68;
  color: var(--ink-soft, #3c5766);
}

.info__note b {
  display: inline-block;
  margin-right: 6px;
  padding: 0 4px;
  border-radius: 2px;
  background: rgba(8, 127, 120, 0.09);
  color: var(--teal-deep, #05635e);
  font-size: 10.5px;
  font-weight: 600;
}

.info__note--warn {
  padding: 7px 9px;
  border-left: 2px solid #b87318;
  background: rgba(184, 115, 24, 0.08);
  color: #7c4d0d;
}

.info__note--warn b {
  background: rgba(184, 115, 24, 0.14);
  color: #7c4d0d;
}

.info__keys {
  display: flex;
  flex-wrap: wrap;
  gap: 5px 12px;
  margin-top: 12px;
  padding-top: 10px;
  border-top: 1px solid var(--line, #e3ded2);
  font-size: 10.5px;
  color: var(--ink-muted, #6b7f8a);
}

.info__keys kbd {
  display: inline-block;
  min-width: 16px;
  margin-right: 3px;
  padding: 0 4px;
  border: 1px solid var(--line-strong, #cfc7b6);
  border-radius: 3px;
  background: #fffdf8;
  font-family: var(--font-mono, monospace);
  font-size: 10px;
  text-align: center;
}

/* 时间轴 */
.timeline {
  position: absolute;
  left: 16px;
  right: 16px;
  bottom: 14px;
  z-index: 11;
  display: flex;
  align-items: center;
  gap: 12px;
  min-height: 58px;
  padding: 8px 16px 7px;
  border: 1px solid rgba(207, 199, 182, 0.8);
  border-radius: 8px;
  background: rgba(250, 249, 245, 0.9);
  backdrop-filter: blur(10px) saturate(130%);
  box-shadow: 0 2px 14px rgba(20, 47, 64, 0.07);
}

.timeline__play {
  display: grid;
  place-items: center;
  flex-shrink: 0;
  width: 32px;
  height: 32px;
  border: 0;
  border-radius: 50%;
  background: var(--teal, #087f78);
  color: #fff;
  cursor: pointer;
  transition: background-color 0.15s ease, transform 0.15s ease;
}

.timeline__play:hover:not(:disabled) {
  background: var(--teal-deep, #05635e);
}

.timeline__play:active:not(:disabled) {
  transform: scale(0.95);
}

.timeline__play:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.timeline__play svg {
  width: 14px;
  height: 14px;
}

.timeline__main {
  flex: 1;
  min-width: 0;
}

.timeline__slider-wrap {
  padding: 0 4px;
}

.timeline__range {
  display: block;
  width: 100%;
  height: 20px;
  margin: 0;
  padding: 0;
  background: transparent;
  appearance: none;
  -webkit-appearance: none;
  cursor: pointer;
}

.timeline__range:focus-visible {
  outline: 2px solid var(--teal, #087f78);
  outline-offset: 4px;
  border-radius: 4px;
}

.timeline__range:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.timeline__range::-webkit-slider-runnable-track {
  height: 4px;
  border-radius: 4px;
  background: linear-gradient(
    90deg,
    var(--teal, #087f78) 0 var(--pct, 0%),
    #d8d2c4 var(--pct, 0%) 100%
  );
}

.timeline__range::-webkit-slider-thumb {
  width: 14px;
  height: 14px;
  margin-top: -5px;
  border: 2px solid #fff;
  border-radius: 50%;
  background: var(--teal, #087f78);
  box-shadow: 0 1px 4px rgba(20, 47, 64, 0.32);
  -webkit-appearance: none;
  appearance: none;
}

.timeline__range::-moz-range-track {
  height: 4px;
  border-radius: 4px;
  background: #d8d2c4;
}

.timeline__range::-moz-range-progress {
  height: 4px;
  border-radius: 4px;
  background: var(--teal, #087f78);
}

.timeline__range::-moz-range-thumb {
  width: 10px;
  height: 10px;
  border: 2px solid #fff;
  border-radius: 50%;
  background: var(--teal, #087f78);
  box-shadow: 0 1px 4px rgba(20, 47, 64, 0.32);
}

.timeline__ticks {
  position: relative;
  height: 12px;
  margin-top: 1px;
}

.timeline__ticks span {
  position: absolute;
  top: 0;
  transform: translateX(-50%);
  font-family: var(--font-mono, monospace);
  font-size: 9px;
  color: var(--ink-muted, #6b7f8a);
  white-space: nowrap;
  transition: color 0.15s ease;
}

.timeline__ticks span.is-current {
  color: var(--teal-deep, #05635e);
  font-weight: 700;
}

.timeline__now {
  flex-shrink: 0;
  min-width: 46px;
  font-family: var(--font-serif, Georgia, serif);
  font-size: 17px;
  font-weight: 600;
  color: var(--ink, #142f40);
  text-align: right;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.timeline__now small {
  margin-left: 2px;
  font-family: var(--font-sans, sans-serif);
  font-size: 10.5px;
  font-weight: 400;
  color: var(--ink-muted, #6b7f8a);
}

.timeline.is-playing .timeline__now {
  color: var(--teal-deep, #05635e);
}

/* ---------- 详情抽屉 ---------- */
.detail {
  position: absolute;
  top: 0;
  right: 0;
  bottom: 0;
  z-index: 16;
  display: flex;
  flex-direction: column;
  width: var(--detail-w);
  max-width: 92%;
  border-left: 1px solid var(--line-strong, #cfc7b6);
  background: rgba(250, 249, 245, 0.97);
  backdrop-filter: blur(12px) saturate(125%);
  box-shadow: -14px 0 36px rgba(20, 47, 64, 0.1);
}

.detail__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 16px 18px 10px 20px;
  flex-shrink: 0;
}

.detail__crumb {
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.12em;
  color: var(--teal-deep, #05635e);
}

.detail__crumb i {
  margin: 0 4px;
  font-style: normal;
  color: var(--line-strong, #cfc7b6);
}

.detail__close {
  display: grid;
  place-items: center;
  width: 28px;
  height: 28px;
  border: 0;
  border-radius: 50%;
  background: transparent;
  color: var(--ink-muted, #6b7f8a);
  font-size: 20px;
  line-height: 1;
  cursor: pointer;
}

.detail__close:hover {
  background: rgba(20, 47, 64, 0.07);
  color: var(--ink, #142f40);
}

.detail__scroll {
  flex: 1;
  min-height: 0;
  padding: 2px 20px 18px;
  overflow-y: auto;
  scrollbar-width: thin;
}

.detail__title {
  display: flex;
  align-items: flex-start;
  flex-wrap: wrap;
  gap: 8px;
}

.detail__title h2 {
  margin: 0;
  font-family: var(--font-serif, Georgia, serif);
  font-size: 25px;
  font-weight: 600;
  line-height: 1.2;
  letter-spacing: 0.01em;
  color: var(--ink, #142f40);
}

.detail__title .tag {
  margin-top: 5px;
}

.detail__orig-name {
  margin: 5px 0 0;
  font-size: 11.5px;
  color: var(--ink-muted, #6b7f8a);
  text-decoration: line-through;
  text-decoration-color: rgba(107, 127, 138, 0.6);
}

.detail__sub {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px 10px;
  margin: 7px 0 14px;
}

.detail__sub code {
  font-family: var(--font-mono, monospace);
  font-size: 12px;
  color: var(--teal-deep, #05635e);
  letter-spacing: 0.03em;
}

.detail__changes {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  margin: 8px 0 0;
  padding: 4px 0;
  border: 0;
  border-radius: 2px;
  background: transparent;
  color: var(--teal-deep, #05635e);
  text-decoration: none;
  transition: background-color 0.15s ease, border-color 0.15s ease;
}

.detail__changes:hover {
  border-color: var(--teal, #087f78);
  background: rgba(8, 127, 120, 0.14);
}

.detail__changes:focus-visible {
  outline: 2px solid var(--teal, #087f78);
  outline-offset: 2px;
}

.detail__changes svg {
  flex-shrink: 0;
  width: 16px;
  height: 16px;
}

.detail__changes span {
  font-size: 13.5px;
  font-weight: 700;
  text-decoration: underline;
  text-decoration-color: rgba(8, 127, 120, 0.45);
  text-underline-offset: 3px;
}

.detail__changes small {
  flex-basis: 100%;
  padding-left: 23px;
  font-size: 10.5px;
  color: var(--ink-soft, #3c5766);
}

.detail__kind {
  padding: 0 6px;
  border: 1px solid var(--line, #e3ded2);
  border-radius: 3px;
  font-size: 10.5px;
  color: var(--ink-soft, #3c5766);
  line-height: 1.6;
}

.prov {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  margin-bottom: 14px;
  padding: 8px 10px;
  border-radius: 0 4px 4px 0;
  font-size: 11.5px;
  line-height: 1.55;
}

.prov--raw {
  border-left: 2px solid var(--teal, #087f78);
  background: rgba(8, 127, 120, 0.06);
}

.prov--raw .prov__dot {
  background: var(--teal, #087f78);
}

.prov--local {
  border-left: 2px solid #b87318;
  background: rgba(184, 115, 24, 0.09);
}

.prov--local .prov__dot {
  background: #b87318;
}

.prov__dot {
  flex-shrink: 0;
  width: 6px;
  height: 6px;
  margin-top: 5px;
  border-radius: 50%;
}

.prov__text {
  display: flex;
  flex-direction: column;
  gap: 1px;
  min-width: 0;
}

.prov__text strong {
  font-weight: 600;
  color: var(--ink, #142f40);
}

.prov--local .prov__text strong {
  color: #7c4d0d;
}

.prov__text small {
  font-size: 10.5px;
  color: var(--ink-muted, #6b7f8a);
}

.facts {
  margin: 0;
  padding: 0;
  border-top: 1px solid var(--line, #e3ded2);
}

.fact {
  display: grid;
  grid-template-columns: 74px minmax(0, 1fr);
  gap: 10px;
  align-items: start;
  padding: 7px 0;
  border-bottom: 1px solid rgba(227, 222, 210, 0.65);
}

.fact dt {
  margin: 0;
  padding-top: 1px;
  font-size: 11.5px;
  color: var(--ink-muted, #6b7f8a);
  overflow-wrap: anywhere;
}

.fact dd {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 3px 7px;
  margin: 0;
  font-size: 13px;
  color: var(--ink, #142f40);
  min-width: 0;
}

.fact__value {
  overflow-wrap: anywhere;
}

.fact__old {
  flex-basis: 100%;
  font-size: 10.5px;
  color: var(--ink-muted, #6b7f8a);
  text-decoration: line-through;
  text-decoration-color: rgba(107, 127, 138, 0.6);
}

.fact--revised dd {
  background: linear-gradient(90deg, rgba(184, 115, 24, 0.07), transparent 90%);
  border-radius: 3px;
  padding: 2px 4px;
  margin: -2px -4px;
}

.detail__hint {
  margin: 12px 0 0;
  padding: 8px 10px;
  border-radius: 4px;
  background: rgba(184, 115, 24, 0.08);
  font-size: 11.5px;
  line-height: 1.6;
  color: #7c4d0d;
}

.detail__hint--warn {
  background: rgba(176, 58, 46, 0.07);
  color: #8a3329;
}

.revisions {
  margin-top: 16px;
}

.revisions__title {
  display: flex;
  align-items: baseline;
  gap: 7px;
  margin: 0 0 8px;
  font-family: var(--font-serif, Georgia, serif);
  font-size: 14px;
  font-weight: 600;
  color: var(--ink, #142f40);
}

.revisions__title small {
  font-family: var(--font-sans, sans-serif);
  font-size: 10px;
  font-weight: 600;
  letter-spacing: 0.04em;
  color: #85500e;
}

.revisions__disclaimer {
  margin: 0 0 10px;
  font-size: 11px;
  line-height: 1.6;
  color: var(--ink-muted, #6b7f8a);
}

.rev {
  margin-bottom: 10px;
  padding: 0 0 0 10px;
  border-left: 2px solid rgba(184, 115, 24, 0.55);
  font-size: 12px;
  line-height: 1.6;
}

.rev__field {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 5px;
  margin: 0 0 2px;
  font-weight: 600;
  color: var(--ink, #142f40);
}

.rev__field code {
  font-family: var(--font-mono, monospace);
  font-size: 10px;
  font-weight: 400;
  color: var(--ink-muted, #6b7f8a);
}

.rev__line {
  margin: 0;
  overflow-wrap: anywhere;
  color: var(--ink-soft, #3c5766);
}

.rev__line--warn {
  color: #94352a;
}

.rev__old {
  color: var(--ink-muted, #6b7f8a);
  text-decoration: line-through;
  text-decoration-color: rgba(107, 127, 138, 0.65);
}

.rev__arrow {
  margin: 0 5px;
  color: #b87318;
}

.rev__new {
  font-weight: 600;
  color: var(--ink, #142f40);
}

.rev__reason {
  margin: 3px 0 0;
  font-size: 11.5px;
  color: var(--ink-soft, #3c5766);
}

.rev__meta {
  margin: 3px 0 0;
  font-family: var(--font-mono, monospace);
  font-size: 9.5px;
  color: var(--ink-muted, #6b7f8a);
  overflow-wrap: anywhere;
}

.detail__foot-note {
  margin: 12px 0 0;
  font-size: 10.5px;
  line-height: 1.6;
  color: var(--ink-muted, #6b7f8a);
}

.detail__actions {
  display: flex;
  gap: 7px;
  flex-shrink: 0;
  padding: 12px 18px 14px;
  border-top: 1px solid var(--line, #e3ded2);
  background: rgba(250, 249, 245, 0.96);
}

.btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: 1 1 auto;
  height: 36px;
  padding: 0 9px;
  border: 1px solid var(--line-strong, #cfc7b6);
  border-radius: 5px;
  background: #fffdf8;
  color: var(--ink, #142f40);
  font: inherit;
  font-size: 12.5px;
  font-weight: 500;
  white-space: nowrap;
  cursor: pointer;
  text-decoration: none;
  transition: background-color 0.15s ease, border-color 0.15s ease, color 0.15s ease;
}

.btn:hover {
  border-color: var(--teal, #087f78);
  color: var(--teal-deep, #05635e);
}

.btn--primary {
  flex: 1.15 1 auto;
  border-color: var(--teal, #087f78);
  background: var(--teal, #087f78);
  color: #fff;
  font-weight: 600;
}

.btn--primary:hover {
  border-color: var(--teal-deep, #05635e);
  background: var(--teal-deep, #05635e);
  color: #fff;
}

.btn--quiet {
  flex: 0 0 auto;
  color: var(--ink-soft, #3c5766);
}

/* 过渡 */
.fade-enter-active,
.fade-leave-active {
  transition: opacity 0.16s ease, transform 0.16s ease;
}

.fade-enter-from,
.fade-leave-to {
  opacity: 0;
  transform: translateY(-4px);
}

.drawer-enter-active,
.drawer-leave-active {
  transition: transform 0.22s ease, opacity 0.22s ease;
}

.drawer-enter-from,
.drawer-leave-to {
  transform: translateX(24px);
  opacity: 0;
}

/* ---------- 响应式 ---------- */
@media (max-width: 1080px) {
  .atlas {
    --rail-w: 240px;
    --detail-w: 316px;
  }

  .rail {
    padding: 16px 14px 12px;
  }

  .tool__label {
    display: none;
  }
}

@media (max-width: 860px) {
  .atlas {
    grid-template-columns: minmax(0, 1fr);
    grid-template-rows: auto minmax(0, 1fr);
    height: calc(100dvh - var(--header-h, 72px));
    min-height: 520px;
  }

  .rail {
    flex-direction: row;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px 10px;
    padding: 9px 12px;
    overflow: visible;
    border-right: 0;
    border-bottom: 1px solid var(--line, #e3ded2);
    z-index: 30;
  }

  .rail__head,
  .rail__label,
  .rail__notes,
  .rail__legend,
  .rail__warn {
    display: none;
  }

  .rail__group {
    flex: 0 1 auto;
    min-width: 0;
  }

  .rail__group--level {
    flex: 0 0 auto;
  }

  .rail__group--province {
    flex: 1 1 124px;
  }

  .rail__group--search {
    flex: 1 1 170px;
  }

  .seg__btn {
    height: 30px;
    padding: 0 8px;
  }

  .seg__count {
    display: none;
  }

  .select,
  .search__input {
    height: 34px;
  }

  .rail__utils {
    flex: 0 0 auto;
    flex-wrap: nowrap;
    gap: 8px;
  }

  .rail__utils :deep(.re-trigger) {
    padding: 6px 9px;
    font-size: 12px;
  }

  .rail__link {
    height: 30px;
    font-size: 12px;
  }

  .stage.has-detail {
    --detail-offset: 0px;
  }

  .stage.has-detail :deep(.map) {
    right: 0;
  }

  .stage__year {
    top: 8px;
    left: 8px;
    padding: 5px 10px 6px;
    gap: 8px;
  }

  .stage__year-num {
    font-size: 26px;
  }

  .stage__year-meta {
    gap: 1px;
    padding-left: 8px;
    line-height: 1.3;
  }

  .stage__year-unit,
  .stage__year-sub {
    line-height: 1.3;
  }

  .stage__year-unit {
    font-size: 11px;
  }

  .tools,
  .stage.has-detail .tools {
    top: 58px;
    right: 8px;
    gap: 4px;
  }

  .stage.has-detail .timeline,
  .timeline {
    right: 8px;
  }

  .stage.has-detail .toast,
  .toast {
    top: 98px;
    right: 8px;
  }

  .stage.has-detail .info,
  .info {
    top: 98px;
    right: 8px;
    width: min(340px, calc(100% - 16px));
    max-height: calc(100% - 162px);
  }

  .tool {
    min-width: 32px;
    height: 32px;
    padding: 0 6px;
  }

  .timeline {
    left: 8px;
    right: 8px;
    bottom: 8px;
    min-height: 52px;
    padding: 6px 10px;
    gap: 9px;
  }

  .timeline__play {
    width: 29px;
    height: 29px;
  }

  .timeline__now {
    font-size: 15px;
    min-width: 40px;
  }

  .timeline__ticks span {
    font-size: 8.5px;
  }

  .detail {
    top: auto;
    left: 0;
    right: 0;
    bottom: 0;
    width: auto;
    max-width: none;
    max-height: 64%;
    border-left: 0;
    border-top: 1px solid var(--line-strong, #cfc7b6);
    border-radius: 12px 12px 0 0;
    box-shadow: 0 -14px 36px rgba(20, 47, 64, 0.16);
  }

  .detail__head {
    padding: 10px 14px 6px 16px;
  }

  .detail__scroll {
    padding: 0 16px 14px;
  }

  .detail__actions {
    padding: 10px 14px 12px;
  }

  .drawer-enter-from,
  .drawer-leave-to {
    transform: translateY(24px);
  }
}

@media (max-width: 560px) {
  .rail__group--province,
  .rail__group--search {
    flex: 1 1 100%;
  }

  .stage__year-meta .tag {
    display: none;
  }

  .timeline__ticks span:nth-child(2),
  .timeline__ticks span:nth-child(4),
  .timeline__ticks span:nth-child(6) {
    display: none;
  }

  .timeline__now small {
    display: none;
  }
}

@media (prefers-reduced-motion: reduce) {
  .stage__progress i,
  .spinner {
    animation: none;
  }

  .fade-enter-active,
  .fade-leave-active,
  .drawer-enter-active,
  .drawer-leave-active {
    transition: none;
  }
}
</style>
