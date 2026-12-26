<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import ChangeMap from '../components/ChangeMap.vue'
import EventProvenance from '../components/EventProvenance.vue'
import PublicPropertyList from '../components/PublicPropertyList.vue'
import RevisionTimeline from '../components/RevisionTimeline.vue'
import { pickPublicProperties, PUBLIC_FEATURE_FIELDS } from '../atlas/publicProperties.js'

const props = defineProps({
  embedded: { type: Boolean, default: false },
  active: { type: Boolean, default: true },
  mapYear: { type: Number, default: null },
  mapProvince: { type: String, default: '' }
})
const emit = defineEmits(['locate'])

// 仅本地构建、回环地址和本地测试服务均显式开启时显示；普通构建不会请求清单。
const LOCAL_RESEARCH_ERRATA_BUILD = import.meta.env.VITE_LOCAL_RESEARCH_ERRATA === '1'
const LOCAL_RESEARCH_ERRATA_HOSTS = new Set(['127.0.0.1', 'localhost', '::1', '[::1]'])
const localResearchErrataLink = ref('')
let localResearchErrataController = null
let localResearchErrataMounted = true

async function checkLocalResearchErrata() {
  if (!LOCAL_RESEARCH_ERRATA_BUILD || typeof window === 'undefined' ||
      window.location.protocol !== 'http:' || !LOCAL_RESEARCH_ERRATA_HOSTS.has(window.location.hostname)) return
  localResearchErrataController = new AbortController()
  try {
    const response = await fetch('/research-errata/manifest.json', {
      cache: 'no-store', credentials: 'omit', signal: localResearchErrataController.signal
    })
    if (!response.ok || response.headers.get('X-Local-Test-Mode') !== 'on') return
    const manifest = await response.json()
    if (localResearchErrataMounted && manifest && manifest.mode === 'local-test' &&
        manifest.local_test_only === true && manifest.loopback_only === true &&
        manifest.publish_allowed === false && manifest.entry_route === '/research-errata/') {
      localResearchErrataLink.value = '/research-errata/'
    }
  } catch {
    // 未启用、不可用或卸载均保持关闭。
  }
}

const PAGE_SIZE = 8
const LEVELS = ['province', 'prefecture', 'county']
const LEVEL_LABEL = { province: '省级', prefecture: '地级', county: '县级' }
const DIFF_TYPE_LABEL = { name: '名称差异', code: '编码差异', geometry: '边界几何差异', added: '快照新增', removed: '快照消失' }

function typeLabel(value, diff) {
  return (diff && DIFF_TYPE_LABEL[value]) || value || '未分类'
}
const DIFF_YEAR_MIN = 1950
const DIFF_YEAR_MAX = 2026
const HISTORY_YEAR_MIN = 1949
const HISTORY_YEAR_MAX = 2026
const TAB_ORDER = ['changes', 'diffs', 'revisions']
const SIDES = [
  { key: 'before', tag: '变更前', indexName: 'beforeName', indexCode: 'beforeCode' },
  { key: 'after', tag: '变更后', indexName: 'afterName', indexCode: 'afterCode' }
]

function textOf(value) {
  if (value === null || value === undefined) return ''
  return String(value).trim()
}

function validDiffYear(value) {
  return /^\d{4}$/.test(value) && Number(value) >= DIFF_YEAR_MIN && Number(value) <= DIFF_YEAR_MAX
}

function validHistoryYear(value) {
  return /^\d{4}$/.test(value) && Number(value) >= HISTORY_YEAR_MIN && Number(value) <= HISTORY_YEAR_MAX
}

function readQuery() {
  const params = new URLSearchParams(window.location.search)
  const rawView = textOf(params.get('view') || params.get('tab')).toLowerCase()
  const view = rawView === 'diffs' || rawView === 'diff' ? 'diffs' : rawView === 'reviews' ? 'reviews' : 'history'
  const rawYear = textOf(params.get('year'))
  return {
    view,
    year: view !== 'diffs' && validHistoryYear(rawYear) ? rawYear : '',
    diffYear: view === 'diffs' && validDiffYear(rawYear) ? rawYear : '2026',
    q: textOf(params.get('q')),
    region: textOf(params.get('region')),
    type: textOf(params.get('type')),
    id: textOf(params.get('id'))
  }
}

function normalizeObject(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const picked = pickPublicProperties(raw)
  const object = {}
  for (const field of PUBLIC_FEATURE_FIELDS) object[field] = textOf(picked[field])
  return object
}

function normalizeItem(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const id = textOf(raw.id)
  if (!id) return null
  return {
    id,
    year: textOf(raw.year),
    title: textOf(raw.title),
    type: textOf(raw.type),
    province: textOf(raw.province),
    name: textOf(raw.name),
    code: textOf(raw.code),
    level: textOf(raw.level),
    source: textOf(raw.source),
    beforeName: textOf(raw.beforeName),
    beforeCode: textOf(raw.beforeCode),
    afterName: textOf(raw.afterName),
    afterCode: textOf(raw.afterCode),
    before: normalizeObject(raw.before),
    after: normalizeObject(raw.after)
  }
}

function levelLabel(value) {
  const key = textOf(value)
  return LEVEL_LABEL[key] || key
}

function validLocator(item) {
  return Boolean(
    item &&
    /^\d{4}$/.test(textOf(item.year)) &&
    LEVELS.includes(textOf(item.level)) &&
    /^\d{6}$/.test(textOf(item.provinceCode)) &&
    textOf(item.featureId)
  )
}

function atlasHref(item) {
  if (!validLocator(item)) return null
  const params = new URLSearchParams({
    year: textOf(item.year),
    province: textOf(item.provinceCode),
    level: textOf(item.level),
    featureId: textOf(item.featureId)
  })
  return `/atlas/?${params.toString()}`
}

function editHref(item) {
  if (!validLocator(item)) return null
  const params = new URLSearchParams({
    year: textOf(item.year),
    province: textOf(item.provinceCode),
    level: textOf(item.level),
    featureId: textOf(item.featureId)
  })
  return `/edit/?${params.toString()}`
}

function regionKey(item) {
  if (item.province) return item.province
  return item.before?.provinceCode || item.after?.provinceCode || ''
}

function provinceLabelOf(item) {
  if (!item) return ''
  const raw = item.province
  if (raw && !/^\d{6}$/.test(raw)) return raw
  const code = raw || item.before?.provinceCode || item.after?.provinceCode || ''
  if (!code) return ''
  const named = [item.before, item.after].find(object => (
    object && object.provinceCode === code && object.provinceName
  ))
  return named?.provinceName || code
}

function titleOf(item) {
  return item.title || item.name || '未命名变更记录'
}

function eventSummary(item) {
  const raw = titleOf(item).replace(/^[★◎●※\s]+/, '').trim()
  if (raw.length <= 28) return raw
  const clause = raw.split(/[，,；;。]/)[0].replace(/[，,；;。]+$/, '').trim()
  if (clause.length >= 4 && clause.length <= 28) return clause
  const subject = item.name || item.afterName || item.beforeName
  return subject ? `${subject}${item.type ? `：${item.type}` : '的变更'}` : `${raw.slice(0, 24)}…`
}

function sideName(item, side) {
  const indexName = side === 'before' ? item.beforeName : item.afterName
  return indexName || item[side]?.name || '未记录'
}

function locatorState(item) {
  const beforeLocated = Boolean(item.before && validLocator(item.before))
  const afterLocated = Boolean(item.after && validLocator(item.after))
  if (beforeLocated && afterLocated) return 'both'
  if (beforeLocated || afterLocated) return 'partial'
  return 'none'
}

function searchable(item) {
  const pieces = [
    item.title, item.type, item.province, item.name, item.code, item.level, item.source,
    item.beforeName, item.beforeCode, item.afterName, item.afterCode
  ]
  for (const side of SIDES) {
    const object = item[side.key]
    if (!object) continue
    pieces.push(
      object.name, object.code, object.featureId, object.level,
      object.provinceName, object.provinceCode, object.year, object.kind
    )
  }
  return pieces.filter(Boolean).join(' ').toLowerCase()
}

function keywordTermsFor(state) {
  return state.q.trim().toLowerCase().split(/\s+/).filter(Boolean)
}

function matchesProvince(item, region) {
  if (!region) return true
  if (!props.embedded || !/^\d{6}$/.test(region)) return regionKey(item) === region
  const codes = [item.province, item.before?.provinceCode, item.after?.provinceCode].filter(code => /^\d{6}$/.test(code || ''))
  if (codes.length) return codes.includes(region)
  // 仅在省名与省码的对应关系唯一时匹配无定位对象的记录。
  const name = item.province
  if (!name) return false
  const matchingCodes = provinceCodesByName.value.get(name)
  return matchingCodes?.size === 1 && matchingCodes.has(region)
}

function filterItems(state) {
  const year = state.kind === 'history' ? state.year : ''
  const region = state.region
  const type = state.type
  const terms = keywordTermsFor(state)
  return state.items.filter(item => {
    if (year && item.year !== year) return false
    if (region && !matchesProvince(item, region)) return false
    if (type && item.type !== type) return false
    if (terms.length) {
      const haystack = searchable(item)
      if (!terms.every(term => haystack.includes(term))) return false
    }
    return true
  })
}

function regionOptionsFor(state) {
  const options = new Map()
  for (const item of state.items) {
    const key = regionKey(item)
    if (!key) continue
    const label = provinceLabelOf(item) || key
    const current = options.get(key)
    if (!current || (current === key && label !== key)) options.set(key, label)
  }
  // 更换年份后原地区筛选可能不再出现在文件中，保留选项避免下拉框显示为空。
  if (state.region && !options.has(state.region)) {
    const name = [...provinceCodesByName.value].find(([, codes]) => codes.size === 1 && codes.has(state.region))?.[0]
    options.set(state.region, name ? `${name}（${state.region}）` : state.region)
  }
  return [...options.entries()]
    .map(([value, label]) => ({ value, label }))
    .sort((a, b) => a.label.localeCompare(b.label, 'zh-CN'))
}

function typeOptionsFor(state) {
  const types = new Set(state.items.map(item => item.type).filter(Boolean))
  if (state.type) types.add(state.type)
  return [...types].sort((a, b) => a.localeCompare(b, 'zh-CN'))
}

function pageCount(list) {
  return Math.max(1, Math.ceil(list.length / PAGE_SIZE))
}

function pageNumber(state, total) {
  return Math.min(Math.max(state.page, 1), total)
}

function pageSlice(list, current) {
  const start = (current - 1) * PAGE_SIZE
  return list.slice(start, start + PAGE_SIZE)
}

function prefersReducedMotion() {
  return typeof window !== 'undefined' && Boolean(window.matchMedia?.('(prefers-reduced-motion: reduce)').matches)
}

function isNarrowScreen() {
  return typeof window !== 'undefined' && Boolean(window.matchMedia?.('(max-width: 860px)').matches)
}

function createState(kind) {
  return {
    kind,
    items: [],
    loading: false,
    error: '',
    loaded: false,
    year: '',
    region: '',
    type: '',
    q: '',
    page: 1,
    selectedId: '',
    sharedPendingId: ''
  }
}

function isChangesRoute() {
  return typeof window !== 'undefined' && window.location.pathname.replace(/\/index\.html$/i, '').replace(/\/+$/, '').toLowerCase() === '/changes'
}

const initialParams = new URLSearchParams(window.location.search)
const urlEnabled = ref(!props.embedded || isChangesRoute() || initialParams.has('view') || initialParams.has('id'))
const initialQuery = urlEnabled.value
  ? readQuery()
  : { view: 'history', year: '', diffYear: '2026', q: '', region: '', type: '', id: '' }
const sharedEventYear = ref(initialQuery.view === 'diffs' ? initialQuery.diffYear : initialQuery.year)
let restoringUrl = false
const historyState = reactive(createState('history'))
const diffState = reactive(createState('diff'))
const provinceCodesByName = computed(() => {
  const result = new Map()
  for (const item of historyState.items.concat(diffState.items)) {
    for (const side of [item.before, item.after]) {
      if (!side?.provinceName || !/^\d{6}$/.test(side.provinceCode)) continue
      if (!result.has(side.provinceName)) result.set(side.provinceName, new Set())
      result.get(side.provinceName).add(side.provinceCode)
    }
  }
  return result
})

if (initialQuery.view === 'diffs') {
  diffState.q = initialQuery.q
  diffState.region = initialQuery.region
  diffState.type = initialQuery.type
  diffState.selectedId = initialQuery.id
  diffState.sharedPendingId = initialQuery.id
} else {
  historyState.year = initialQuery.year
  historyState.q = initialQuery.q
  historyState.region = initialQuery.region
  historyState.type = initialQuery.type
  historyState.selectedId = initialQuery.id
  historyState.sharedPendingId = initialQuery.id
}

const diffYear = ref(initialQuery.diffYear)
const diffYearOptions = Array.from(
  { length: DIFF_YEAR_MAX - DIFF_YEAR_MIN + 1 },
  (_, index) => String(DIFF_YEAR_MAX - index)
)
const mode = ref(initialQuery.view === 'diffs' ? 'diffs' : initialQuery.view === 'reviews' ? 'revisions' : 'changes')
const timelineMounted = ref(initialQuery.view === 'reviews')
const selectedYear = ref(initialQuery.view === 'reviews' ? initialQuery.year : '')
const revisionKind = ref('history')
const copyState = ref('idle')
const moreFiltersOpen = ref(Boolean(initialQuery.region || initialQuery.type))
const listRef = ref(null)
const detailRef = ref(null)
const embeddedSelection = ref({ history: null, diff: null })

let historyController = null
let diffController = null
let historySequence = 0
let diffSequence = 0
let copyTimer = null

const active = computed(() => (mode.value === 'diffs' || (mode.value === 'revisions' && revisionKind.value === 'diff') ? diffState : historyState))
const isDiffMode = computed(() => active.value.kind === 'diff')

const items = computed(() => active.value.items)
// 首次进入某个数据源时，装载请求会在 mounted/切换后启动；此处先呈现加载态，避免闪现空状态。
const loading = computed(() => (
  active.value.loading || (!active.value.loaded && !active.value.error)
))
const loadError = computed(() => active.value.error)

const yearFilter = computed({
  get: () => active.value.year,
  set: value => { active.value.year = value }
})
const regionFilter = computed({
  get: () => active.value.region,
  set: value => { active.value.region = value }
})
const typeFilter = computed({
  get: () => active.value.type,
  set: value => { active.value.type = value }
})
const qFilter = computed({
  get: () => active.value.q,
  set: value => { active.value.q = value }
})
const page = computed({
  get: () => active.value.page,
  set: value => { active.value.page = value }
})
const selectedId = computed({
  get: () => active.value.selectedId,
  set: value => { active.value.selectedId = value }
})

const hasFilters = computed(() => {
  const state = active.value
  return Boolean(
    (!props.embedded && state.kind === 'history' && state.year) ||
    (state.region && (!props.embedded || state.region !== textOf(props.mapProvince))) ||
    state.type ||
    state.q.trim()
  )
})

const moreFilterCount = computed(() => {
  const state = active.value
  let count = 0
  if (state.region && (!props.embedded || state.region !== textOf(props.mapProvince))) count += 1
  if (state.type) count += 1
  return count
})

const historyFiltered = computed(() => filterItems(historyState))
const diffFiltered = computed(() => filterItems(diffState))
const filtered = computed(() => (isDiffMode.value ? diffFiltered.value : historyFiltered.value))

const historyRegionOptions = computed(() => regionOptionsFor(historyState))
const diffRegionOptions = computed(() => regionOptionsFor(diffState))
const regionOptions = computed(() => (
  isDiffMode.value ? diffRegionOptions.value : historyRegionOptions.value
))

const historyYearOptions = Array.from(
  { length: HISTORY_YEAR_MAX - HISTORY_YEAR_MIN + 1 },
  (_, index) => String(HISTORY_YEAR_MAX - index)
)

function openDiffForHistoryYear() {
  if (!validDiffYear(historyState.year)) return
  diffYear.value = historyState.year
  diffState.selectedId = ''
  mode.value = 'diffs'
  loadDiff()
}

const historyTypeOptions = computed(() => typeOptionsFor(historyState))
const diffTypeOptions = computed(() => typeOptionsFor(diffState))
const typeOptions = computed(() => (
  isDiffMode.value ? diffTypeOptions.value : historyTypeOptions.value
))

const historyTotalPages = computed(() => pageCount(historyFiltered.value))
const diffTotalPages = computed(() => pageCount(diffFiltered.value))
const totalPages = computed(() => (
  isDiffMode.value ? diffTotalPages.value : historyTotalPages.value
))

const historyCurrentPage = computed(() => pageNumber(historyState, historyTotalPages.value))
const diffCurrentPage = computed(() => pageNumber(diffState, diffTotalPages.value))
const currentPage = computed(() => (
  isDiffMode.value ? diffCurrentPage.value : historyCurrentPage.value
))

const historyPageItems = computed(() => pageSlice(historyFiltered.value, historyCurrentPage.value))
const diffPageItems = computed(() => pageSlice(diffFiltered.value, diffCurrentPage.value))
const pageItems = computed(() => (isDiffMode.value ? diffPageItems.value : historyPageItems.value))

const pageNumbers = computed(() => {
  const total = totalPages.value
  const current = currentPage.value
  if (total <= 5) {
    return Array.from({ length: total }, (_, index) => ({
      key: String(index + 1),
      value: index + 1
    }))
  }
  const pages = [...new Set([1, total, current - 1, current, current + 1])]
    .filter(value => value >= 1 && value <= total)
    .sort((a, b) => a - b)
  const result = []
  for (let index = 0; index < pages.length; index += 1) {
    if (index > 0 && pages[index] - pages[index - 1] > 1) {
      result.push({ key: `gap-${pages[index]}`, ellipsis: true })
    }
    result.push({ key: String(pages[index]), value: pages[index] })
  }
  return result
})

const rangeText = computed(() => {
  if (!filtered.value.length) return ''
  const start = (currentPage.value - 1) * PAGE_SIZE + 1
  const end = Math.min(filtered.value.length, start + PAGE_SIZE - 1)
  return `${start}–${end}`
})

const selected = computed(() => props.embedded
  ? embeddedSelection.value[active.value.kind]
  : active.value.items.find(item => item.id === selectedId.value) || null
)

const sideCards = computed(() => {
  const event = selected.value
  if (!event) return []
  return SIDES.map(side => {
    const object = event[side.key] || null
    const located = Boolean(object && validLocator(object))
    const indexName = event[side.indexName]
    const indexCode = event[side.indexCode]
    const properties = object ? pickPublicProperties(object) : {}
    let notice = ''
    if (!object) {
      notice = indexName || indexCode
        ? '只有索引线索，还没有可定位的对象。'
        : '没有可定位的对象。'
    } else if (!located) {
      const missing = []
      if (!/^\d{4}$/.test(object.year)) missing.push('有效年份')
      if (!/^\d{6}$/.test(object.provinceCode)) missing.push('省份代码')
      if (!LEVELS.includes(object.level)) missing.push('有效层级')
      if (!object.featureId) missing.push('要素 ID')
      notice = `缺少${missing.join('、')}，暂时无法定位。`
    }
    return {
      key: side.key,
      tag: side.tag,
      object,
      located,
      displayName: object
        ? (object.name || indexName || '未提供名称')
        : '未定位对象',
      displayCode: object ? (object.code || indexCode || '') : '',
      properties,
      notice,
      indexNote: !object && (indexName || indexCode)
        ? [indexName, indexCode].filter(Boolean).join(' · ')
        : '',
      atlasHref: located ? atlasHref(object) : null,
      editHref: located ? editHref(object) : null
    }
  })
})

const compareHref = computed(() => {
  const event = selected.value
  if (!event) return null
  const before = event.before
  const after = event.after
  if (!validLocator(before) || !validLocator(after)) return null
  if (before.level !== after.level || before.provinceCode !== after.provinceCode) return null
  const params = new URLSearchParams({
    year: before.year,
    to: after.year,
    province: before.provinceCode,
    level: before.level
  })
  return `/compare/?${params.toString()}`
})

const compareNote = computed(() => {
  const event = selected.value
  if (!event) return ''
  if (!event.before || !event.after) return '前后对象不完整，暂时无法双年对照。'
  if (!validLocator(event.before) || !validLocator(event.after)) {
    return '有对象未定位，暂时无法双年对照。'
  }
  if (event.before.level !== event.after.level || event.before.provinceCode !== event.after.provinceCode) {
    return '前后年份的省份或层级不同，请分别查看各年的地图。'
  }
  return ''
})

const copyLabel = computed(() => {
  if (copyState.value === 'copied') return '已复制链接'
  if (copyState.value === 'failed') return '复制失败，请重试'
  return '复制此记录链接'
})

const shareNotice = computed(() => {
  const state = active.value
  if (!state.loaded || state.error || !state.sharedPendingId) return ''
  return '分享链接已失效，或记录不在筛选结果中。请清除筛选或重选记录。'
})

const copyMessage = computed(() => {
  if (copyState.value === 'copied') return '链接已复制，包含当前数据源、筛选条件与选中记录。'
  if (copyState.value === 'failed') return props.embedded ? '浏览器未允许自动复制，请重试。' : '浏览器未允许自动复制，请手动复制地址栏链接。'
  return ''
})

function buildUrl(id = active.value.selectedId, share = false) {
  const state = active.value
  const url = new URL(props.embedded && share ? '/changes/' : window.location.href, window.location.origin)
  const params = new URLSearchParams(props.embedded && share ? window.location.search : url.search)
  for (const key of ['view', 'tab', 'year', 'region', 'type', 'q', 'id']) params.delete(key)
  const event = props.embedded ? selected.value : null
  const eventYear = event?.year || (state.sharedPendingId ? sharedEventYear.value : '')
  if (mode.value === 'revisions') {
    params.set('view', 'reviews')
    if (eventYear || selectedYear.value) params.set('year', eventYear || selectedYear.value)
  } else if (state.kind === 'diff') {
    params.set('view', 'diffs')
    params.set('year', eventYear || diffYear.value)
  } else {
    if (props.embedded) params.set('view', 'history')
    if (eventYear || state.year) params.set('year', eventYear || state.year)
  }
  if (props.embedded && validHistoryYear(textOf(props.mapYear))) {
    if (textOf(props.mapYear) !== params.get('year')) params.set('mapYear', textOf(props.mapYear))
    else params.delete('mapYear')
  }
  if (state.region && (!event || matchesProvince(event, state.region))) params.set('region', event ? regionKey(event) : state.region)
  if (state.type && (!event || event.type === state.type)) params.set('type', state.type)
  if (state.q.trim() && (!event || keywordTermsFor(state).every(term => searchable(event).includes(term)))) params.set('q', state.q.trim())
  if (id) params.set('id', id)
  url.search = params.toString()
  if (share) url.hash = ''
  return url.href
}

function syncUrl() {
  if ((props.embedded && (!props.active || !urlEnabled.value)) || restoringUrl) return
  try {
    const next = buildUrl()
    if (next !== window.location.href) {
      window.history.replaceState(window.history.state, '', next)
    }
  } catch (error) {
    /* 地址栏同步失败不影响筛选与查看 */
  }
}

function resetCopyState() {
  clearTimeout(copyTimer)
  copyState.value = 'idle'
}

function resetFilters() {
  const state = active.value
  if (!props.embedded) {
    state.year = ''
    state.region = ''
  } else {
    state.region = /^\d{6}$/.test(textOf(props.mapProvince)) ? textOf(props.mapProvince) : ''
  }
  state.type = ''
  state.q = ''
  state.page = 1
  moreFiltersOpen.value = false
}

async function copyText(value) {
  try {
    if (navigator.clipboard?.writeText && window.isSecureContext) {
      await navigator.clipboard.writeText(value)
      return true
    }
  } catch (error) {
    /* 继续尝试兼容复制 */
  }
  const activeElement = document.activeElement
  const area = document.createElement('textarea')
  area.value = value
  area.setAttribute('readonly', '')
  area.setAttribute('aria-hidden', 'true')
  area.style.cssText = 'position:fixed;top:-1000px;left:-1000px;opacity:0;'
  document.body.appendChild(area)
  let copied = false
  try {
    area.focus()
    area.select()
    copied = document.execCommand('copy')
  } catch (error) {
    copied = false
  }
  area.remove()
  if (activeElement?.isConnected && typeof activeElement.focus === 'function') activeElement.focus()
  return copied
}

async function copySelectedLink() {
  if (!selected.value) return
  const copied = await copyText(buildUrl(selected.value.id, true))
  copyState.value = copied ? 'copied' : 'failed'
  clearTimeout(copyTimer)
  copyTimer = setTimeout(() => {
    if (copyState.value !== 'idle') copyState.value = 'idle'
  }, 2800)
}

function forwardLocate(item) {
  if (!validLocator(item)) return
  emit('locate', {
    year: Number(item.year),
    level: textOf(item.level),
    provinceCode: textOf(item.provinceCode),
    featureId: textOf(item.featureId)
  })
}

function selectItem(item) {
  if (active.value.sharedPendingId) active.value.sharedPendingId = ''
  if (selectedId.value !== item.id) selectedId.value = item.id
  if (props.embedded) {
    urlEnabled.value = true
    embeddedSelection.value = { ...embeddedSelection.value, [active.value.kind]: item }
    const candidates = [item.after, item.before].filter(validLocator)
    const current = candidates.find(side => Number(side.year) === props.mapYear)
    forwardLocate(current || candidates[0])
    return
  }
  if (!isNarrowScreen()) return
  nextTick(() => {
    detailRef.value?.scrollIntoView({
      behavior: prefersReducedMotion() ? 'auto' : 'smooth',
      block: 'start'
    })
  })
}

function goPage(next) {
  const target = Math.max(1, Math.min(totalPages.value, next))
  if (target === currentPage.value) return
  page.value = target
  if (props.embedded) return
  nextTick(() => {
    listRef.value?.scrollIntoView({
      behavior: prefersReducedMotion() ? 'auto' : 'smooth',
      block: 'start'
    })
  })
}

function activateMode(next) {
  if (!TAB_ORDER.includes(next)) return
  if (next === 'revisions') {
    revisionKind.value = active.value.kind
    selectedYear.value = selected.value?.year || (props.embedded ? textOf(props.mapYear) : '')
    mode.value = 'revisions'
    timelineMounted.value = true
    return
  }
  mode.value = next
  if (next === 'diffs') ensureDiff()
  else ensureHistory()
}

function onTabKey(event) {
  if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return
  event.preventDefault()
  let next = mode.value
  if (event.key === 'Home') {
    next = TAB_ORDER[0]
  } else if (event.key === 'End') {
    next = TAB_ORDER[TAB_ORDER.length - 1]
  } else {
    const direction = event.key === 'ArrowRight' ? 1 : -1
    const index = TAB_ORDER.indexOf(mode.value)
    next = TAB_ORDER[(index + direction + TAB_ORDER.length) % TAB_ORDER.length]
  }
  activateMode(next)
  nextTick(() => document.getElementById(`changes-tab-${next}`)?.focus())
}

function changeDiffYear(event) {
  const value = textOf(event.target.value)
  if (!validDiffYear(value)) return
  if (value === diffYear.value && !diffState.error) return
  diffYear.value = value
  diffState.selectedId = ''
  loadDiff()
}

function focusSelection(state, list) {
  const index = list.findIndex(item => item.id === state.selectedId)
  state.page = index >= 0 ? Math.floor(index / PAGE_SIZE) + 1 : 1
}

function resolveSharedSelection(state, list) {
  if (!state.sharedPendingId) return
  const record = (props.embedded ? state.items : list).find(item => item.id === state.sharedPendingId)
  if (!record) return
  state.selectedId = state.sharedPendingId
  state.sharedPendingId = ''
  if (props.embedded) embeddedSelection.value = { ...embeddedSelection.value, [state.kind]: record }
  const index = list.findIndex(item => item.id === record.id)
  state.page = index < 0 ? 1 : Math.floor(index / PAGE_SIZE) + 1
}

function reconcileSelection(state, list) {
  if (props.embedded) return
  if (state.sharedPendingId) return
  if (!list.length) {
    if (state.selectedId) state.selectedId = ''
    return
  }
  if (!list.some(item => item.id === state.selectedId)) {
    state.selectedId = list[0].id
  }
}

function maybeScrollToLinkedRecord(state) {
  const view = state.kind === 'diff' ? 'diffs' : 'history'
  if (!initialQuery.id || initialQuery.view !== view) return
  if (state.selectedId !== initialQuery.id || !isNarrowScreen()) return
  nextTick(() => {
    if (state.selectedId !== initialQuery.id || !isNarrowScreen()) return
    detailRef.value?.scrollIntoView({ block: 'start' })
  })
}

function errorMessageFor(label, message) {
  if (message === '格式不正确') return `${label}内容格式不正确，无法读取记录。`
  if (/^HTTP \d+$/.test(message)) return `${label}请求失败（${message}），请稍后重试。`
  return `无法读取${label}，请检查网络或本地数据服务后重试。`
}

function ensureHistory() {
  if (historyState.loaded || historyState.loading) return
  loadHistory()
}

function ensureDiff() {
  if (diffState.loaded || diffState.loading) return
  loadDiff()
}

async function loadHistory() {
  historyController?.abort()
  const sequence = ++historySequence
  const controller = new AbortController()
  historyController = controller
  historyState.loading = true
  historyState.error = ''
  historyState.loaded = false
  try {
    const response = await fetch('/changes/index.json', {
      signal: controller.signal,
      headers: { Accept: 'application/json' },
      cache: 'no-store'
    })
    if (!response.ok) throw new Error(`HTTP ${response.status}`)
    const data = await response.json()
    if (!Array.isArray(data)) throw new Error('格式不正确')
    if (sequence !== historySequence) return
    historyState.items = data.map(normalizeItem).filter(Boolean)
    historyState.loaded = true
    if (!props.embedded && !historyState.selectedId && !historyState.year && !historyState.region && !historyState.type && !historyState.q.trim()) {
      const latest = historyState.items.filter(item => locatorState(item) !== 'none')
        .sort((a, b) => Number(b.year || 0) - Number(a.year || 0))[0]
      if (latest) historyState.selectedId = latest.id
    }
    const filteredList = historyFiltered.value
    resolveSharedSelection(historyState, filteredList)
    if (!historyState.sharedPendingId) focusSelection(historyState, filteredList)
    historyState.loading = false
    maybeScrollToLinkedRecord(historyState)
  } catch (error) {
    if (error?.name === 'AbortError' || sequence !== historySequence) return
    historyState.items = []
    historyState.loading = false
    historyState.error = errorMessageFor('变更索引', error?.message || '')
  }
}

async function loadDiff() {
  diffController?.abort()
  const sequence = ++diffSequence
  const controller = new AbortController()
  diffController = controller
  const year = diffYear.value
  diffState.loading = true
  diffState.error = ''
  diffState.loaded = false
  diffState.items = []
  diffState.page = 1
  if (!validDiffYear(year)) {
    diffState.loaded = true
    diffState.loading = false
    return
  }
  try {
    const response = await fetch(`/changes/diffs/${year}.json`, {
      signal: controller.signal,
      headers: { Accept: 'application/json' },
      cache: 'no-store'
    })
    if (sequence !== diffSequence) return
    if (response.status === 404) {
      diffState.loaded = true
      diffState.loading = false
      return
    }
    if (!response.ok) throw new Error(`HTTP ${response.status}`)
    const data = await response.json()
    if (!Array.isArray(data)) throw new Error('格式不正确')
    if (sequence !== diffSequence || year !== diffYear.value) return
    diffState.items = data.map(normalizeItem).filter(Boolean)
    diffState.loaded = true
    const filteredList = diffFiltered.value
    resolveSharedSelection(diffState, filteredList)
    if (!diffState.sharedPendingId) focusSelection(diffState, filteredList)
    diffState.loading = false
    maybeScrollToLinkedRecord(diffState)
    const mapYear = textOf(props.mapYear)
    if (props.embedded && !diffState.sharedPendingId && validHistoryYear(mapYear) && mapYear !== diffYear.value) {
      diffYear.value = mapYear
      loadDiff()
    }
  } catch (error) {
    if (error?.name === 'AbortError' || sequence !== diffSequence) return
    diffState.items = []
    diffState.loading = false
    diffState.error = errorMessageFor('年度差异文件', error?.message || '')
  }
}

function retryActive() {
  if (isDiffMode.value) loadDiff()
  else loadHistory()
}

watch(() => [props.embedded, props.mapYear, props.mapProvince], ([embedded, year, province], previous) => {
  if (!embedded || !props.active) return
  const yearText = textOf(year)
  const region = /^\d{6}$/.test(textOf(province)) ? textOf(province) : ''
  historyState.year = validHistoryYear(yearText) ? yearText : ''
  if (region || previous?.[2] || !urlEnabled.value) {
    historyState.region = region
    diffState.region = region
  }
  if (!diffState.sharedPendingId && validHistoryYear(yearText) && diffYear.value !== yearText) {
    diffYear.value = yearText
    diffState.loaded = false
    if (mode.value === 'diffs') loadDiff()
  }
  if (mode.value === 'revisions') selectedYear.value = historyState.year
}, { immediate: true })

watch(() => [historyState.year, historyState.region, historyState.type, historyState.q], () => {
  historyState.page = 1
  if (mode.value === 'changes') resetCopyState()
})

watch(() => [diffState.region, diffState.type, diffState.q], () => {
  diffState.page = 1
  if (mode.value === 'diffs') resetCopyState()
})

watch(historyTotalPages, total => {
  if (historyState.page > total) historyState.page = total
  if (historyState.page < 1) historyState.page = 1
})

watch(diffTotalPages, total => {
  if (diffState.page > total) diffState.page = total
  if (diffState.page < 1) diffState.page = 1
})

watch(historyFiltered, list => {
  if (!historyState.loaded || historyState.loading || historyState.error) return
  if (historyState.sharedPendingId) resolveSharedSelection(historyState, list)
})

watch(diffFiltered, list => {
  if (!diffState.loaded || diffState.loading || diffState.error) return
  if (diffState.sharedPendingId) resolveSharedSelection(diffState, list)
})

watch(
  [historyPageItems, () => historyState.loaded, () => historyState.loading, () => historyState.error],
  ([list]) => {
    if (!historyState.loaded || historyState.loading || historyState.error) return
    reconcileSelection(historyState, list)
  },
  { immediate: true }
)

watch(
  [diffPageItems, () => diffState.loaded, () => diffState.loading, () => diffState.error],
  ([list]) => {
    if (!diffState.loaded || diffState.loading || diffState.error) return
    reconcileSelection(diffState, list)
  },
  { immediate: true }
)

watch(selectedId, () => {
  resetCopyState()
})

watch(mode, () => {
  resetCopyState()
})

watch(
  [
    mode,
    urlEnabled,
    embeddedSelection,
    () => props.mapYear,
    diffYear,
    () => historyState.year,
    () => historyState.region,
    () => historyState.type,
    () => historyState.q,
    () => historyState.selectedId,
    () => diffState.region,
    () => diffState.type,
    () => diffState.q,
    () => diffState.selectedId
  ],
  syncUrl,
  { immediate: true }
)

function onPopState() {
  if (!props.embedded || !props.active) return
  const params = new URLSearchParams(window.location.search)
  const enabled = isChangesRoute() || params.has('view') || params.has('id')
  const query = enabled ? readQuery() : { view: 'history', year: '', diffYear: '2026', q: '', region: '', type: '', id: '' }
  restoringUrl = true
  urlEnabled.value = enabled
  sharedEventYear.value = query.view === 'diffs' ? query.diffYear : query.year
  embeddedSelection.value = { history: null, diff: null }
  for (const state of [historyState, diffState]) {
    state.selectedId = ''
    state.sharedPendingId = ''
    state.q = ''
    state.region = ''
    state.type = ''
    state.page = 1
  }
  const state = query.view === 'diffs' ? diffState : historyState
  const mapRegion = textOf(props.mapProvince)
  const region = /^\d{6}$/.test(mapRegion) ? mapRegion : ''
  historyState.region = region
  diffState.region = region
  state.q = query.q
  state.region = query.region || region
  state.type = query.type
  state.selectedId = query.id
  state.sharedPendingId = query.id
  historyState.year = validHistoryYear(textOf(props.mapYear)) ? textOf(props.mapYear) : query.year
  revisionKind.value = 'history'
  mode.value = query.view === 'diffs' ? 'diffs' : query.view === 'reviews' ? 'revisions' : 'changes'
  if (query.view === 'reviews') {
    timelineMounted.value = true
    selectedYear.value = query.year || textOf(props.mapYear)
  }
  if (query.view === 'diffs') {
    diffYear.value = query.diffYear
    loadDiff()
  } else if (historyState.loaded && !historyState.loading) {
    resolveSharedSelection(historyState, historyFiltered.value)
  } else {
    ensureHistory()
  }
  nextTick(() => { restoringUrl = false })
}

watch(() => props.active, (isActive, wasActive) => {
  if (props.embedded && isActive && !wasActive) onPopState()
})

onMounted(() => {
  checkLocalResearchErrata()
  if (props.embedded) window.addEventListener('popstate', onPopState)
  if (mode.value === 'diffs') loadDiff()
  else loadHistory()
})

onBeforeUnmount(() => {
  localResearchErrataMounted = false
  localResearchErrataController?.abort()
  window.removeEventListener('popstate', onPopState)
  historySequence += 1
  diffSequence += 1
  historyController?.abort()
  diffController?.abort()
  clearTimeout(copyTimer)
})
</script>

<template>
  <div class="changes-page" :class="{ 'changes-page--embedded': embedded }">
    <header v-if="!embedded" class="page-header">
      <h1>区划变更</h1>
    </header>

    <div v-if="localResearchErrataLink" class="local-research-errata" role="note">
      <span class="local-research-errata-scope">本地测试模式 · 仅本机回环 · 独立于公开事件索引</span>
      <a
        class="local-research-errata-link"
        :href="localResearchErrataLink"
        aria-label="研究勘误（本地测试独立入口，不计入公开事件索引）"
      >研究勘误</a>
    </div>

    <div class="mode-tabs" role="tablist" aria-label="查看内容">
      <button
        id="changes-tab-changes"
        class="mode-tab"
        :class="{ active: mode === 'changes' }"
        type="button"
        role="tab"
        aria-controls="changes-panel"
        :aria-selected="mode === 'changes'"
        :tabindex="mode === 'changes' ? 0 : -1"
        @click="activateMode('changes')"
        @keydown="onTabKey"
      >
        历史变更
        <span v-if="historyState.loaded && historyState.items.length" class="tab-count">
          {{ historyState.items.length }}
        </span>
      </button>
      <button
        id="changes-tab-diffs"
        class="mode-tab"
        :class="{ active: mode === 'diffs' }"
        type="button"
        role="tab"
        aria-controls="diffs-panel"
        :aria-selected="mode === 'diffs'"
        :tabindex="mode === 'diffs' ? 0 : -1"
        @click="activateMode('diffs')"
        @keydown="onTabKey"
      >
        年度差异
        <span v-if="diffState.loaded && diffState.items.length" class="tab-count">
          {{ diffState.items.length }}
        </span>
      </button>
      <button
        id="changes-tab-revisions"
        class="mode-tab"
        :class="{ active: mode === 'revisions' }"
        type="button"
        role="tab"
        aria-controls="revisions-panel"
        :aria-selected="mode === 'revisions'"
        :tabindex="mode === 'revisions' ? 0 : -1"
        @click="activateMode('revisions')"
        @keydown="onTabKey"
      >
        协作修订
      </button>
    </div>

    <div
      v-show="mode !== 'revisions'"
      :id="isDiffMode ? 'diffs-panel' : 'changes-panel'"
      role="tabpanel"
      :aria-labelledby="isDiffMode ? 'changes-tab-diffs' : 'changes-tab-changes'"
    >
      <div v-if="loading" class="state-card" role="status">
        <div class="spinner" aria-hidden="true"></div>
        <p>{{ isDiffMode ? `正在读取 ${diffYear} 年差异…` : '正在读取历史变更…' }}</p>
      </div>

      <div v-if="loadError" class="state-card" role="alert">
        <div class="state-icon" aria-hidden="true">!</div>
        <h2>{{ isDiffMode ? '年度差异加载失败' : '历史变更加载失败' }}</h2>
        <p>{{ loadError }}</p>
        <button class="state-action" type="button" @click="retryActive">重新加载</button>
      </div>

      <template v-if="(!loading && !loadError) || (embedded && selected)">
        <div v-if="!items.length && !(embedded && selected)" class="state-card">
          <div class="state-icon" aria-hidden="true">∅</div>
          <h2>{{ isDiffMode ? `${diffYear} 年暂无年度差异` : '暂无历史区划变更记录' }}</h2>
          <p v-if="isDiffMode">该年份的差异可能尚未生成，可换一年再试；相邻年份的差异也可能来自制图精度变化。</p>
          <label v-if="isDiffMode" class="empty-year">选择年份
            <select :value="diffYear" :disabled="embedded" @change="changeDiffYear">
              <option v-if="embedded && diffYear === '1949'" value="1949">1949 年（基准年）</option>
              <option v-for="year in diffYearOptions" :key="year" :value="year">{{ year }} 年</option>
            </select>
          </label>
          <p v-else>暂时没有可查看的记录，请稍后再试。</p>
          <button v-if="isDiffMode" class="state-action" type="button" @click="loadDiff">重新加载</button>
        </div>

        <template v-else>
          <section class="filters" aria-label="筛选记录">
            <label class="field field--keyword">
              <span>关键词</span>
              <div class="search-box">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true">
                  <circle cx="10.8" cy="10.8" r="6.5" />
                  <path d="m16 16 4.2 4.2" />
                </svg>
                <input
                  v-model="qFilter"
                  type="search"
                  :placeholder="isDiffMode ? '输入地名或代码' : '输入地名、代码或文号'"
                  autocomplete="off"
                  aria-label="按关键词筛选"
                >
              </div>
            </label>
            <label class="field field--year">
              <span>{{ isDiffMode ? '差异年份' : '年份' }}</span>
              <select
                v-if="isDiffMode"
                :value="diffYear"
                :disabled="embedded"
                aria-label="选择年度差异年份"
                @change="changeDiffYear"
              >
                <option v-if="embedded && diffYear === '1949'" value="1949">1949 年（基准年）</option>
                <option v-for="year in diffYearOptions" :key="year" :value="year">
                  {{ year }} 年
                </option>
              </select>
              <select v-else v-model="yearFilter" :disabled="embedded" aria-label="选择年份">
                <option value="">全部年份</option>
                <option v-for="year in historyYearOptions" :key="year" :value="year">
                  {{ year }} 年{{ year === '1949' ? '（基准年）' : '' }}
                </option>
              </select>
            </label>
            <button v-if="hasFilters" class="clear-filters" type="button" @click="resetFilters">
              清除筛选
            </button>
            <details
              class="more-filters"
              :open="moreFiltersOpen"
              @toggle="moreFiltersOpen = $event.target.open"
            >
              <summary>
                更多筛选
                <span v-if="moreFilterCount" class="filter-count">已选 {{ moreFilterCount }} 项</span>
              </summary>
              <div class="more-fields">
                <label class="field">
                  <span>地区</span>
                  <select v-model="regionFilter" :disabled="embedded" aria-label="按地区筛选">
                    <option value="">全部地区</option>
                    <option v-for="region in regionOptions" :key="region.value" :value="region.value">
                      {{ region.label }}
                    </option>
                  </select>
                </label>
                <label class="field">
                  <span>类型</span>
                  <select v-model="typeFilter" aria-label="按类型筛选">
                    <option value="">全部类型</option>
                    <option v-for="type in typeOptions" :key="type" :value="type">{{ typeLabel(type, isDiffMode) }}</option>
                  </select>
                </label>
              </div>
            </details>
          </section>

          <p v-if="isDiffMode" class="scope-note">
            <strong>差异说明</strong>
            <span>相邻年份的地图差异也可能来自制图精度变化。</span>
          </p>

          <div class="results-bar">
            <span>
              <strong>{{ filtered.length }}</strong> {{ isDiffMode ? '条差异' : '条记录' }}
              <template v-if="hasFilters"> · 全部 {{ items.length }} 条</template>
            </span>
            <span v-if="filtered.length">第 {{ rangeText }} 条</span>
          </div>

          <div v-if="shareNotice" class="share-notice" role="status">
            {{ shareNotice }}
          </div>

          <div v-if="!filtered.length && !loading && !loadError" class="state-card">
            <div class="state-icon" aria-hidden="true">∅</div>
            <h2>没有符合条件的记录</h2>
            <p>
              {{ isDiffMode
                ? '当前条件下没有差异，请调整上方筛选。'
                : '当前条件下没有记录，请调整上方筛选。' }}
            </p>
            <p v-if="!isDiffMode && yearFilter === '1949'">1949 年为基准年，没有上一年可供对照。</p>
          </div>

          <div v-if="filtered.length || (embedded && selected)" class="workspace">
            <section v-if="filtered.length" ref="listRef" class="list-panel" aria-label="记录列表">
              <ul class="event-list">
                <li v-for="item in pageItems" :key="item.id">
                  <button
                    class="event-card"
                    :class="{ selected: embedded ? item === selected : item.id === selectedId }"
                    type="button"
                    :aria-pressed="embedded ? item === selected : item.id === selectedId"
                    @click="selectItem(item)"
                  >
                    <span class="event-card-top">
                      <span class="year-chip">{{ item.year || '年份未记录' }}</span>
                      <span class="type-chip">{{ typeLabel(item.type, isDiffMode) }}</span>
                      <span v-if="locatorState(item) !== 'both'" class="locator-warn">
                        {{ locatorState(item) === 'none' ? '未定位' : '部分未定位' }}
                      </span>
                    </span>
                    <strong>
                      {{ eventSummary(item) }}<span v-if="eventSummary(item) !== titleOf(item)" class="sr-only">{{ titleOf(item) }}</span>
                    </strong>
                    <span class="event-transition">
                      <span>{{ sideName(item, 'before') }}</span>
                      <i aria-hidden="true">→</i>
                      <span>{{ sideName(item, 'after') }}</span>
                    </span>
                    <span class="event-meta">
                      <span v-if="provinceLabelOf(item)">{{ provinceLabelOf(item) }}</span>
                      <span v-if="levelLabel(item.level)">{{ levelLabel(item.level) }}</span>
                    </span>
                  </button>
                </li>
              </ul>

              <nav v-if="totalPages > 1" class="pagination" aria-label="记录分页">
                <button
                  type="button"
                  :disabled="currentPage <= 1"
                  aria-label="上一页"
                  @click="goPage(currentPage - 1)"
                >上一页</button>
                <div class="page-numbers">
                  <template v-for="pageItem in pageNumbers" :key="pageItem.key">
                    <span v-if="pageItem.ellipsis" class="page-ellipsis" aria-hidden="true">…</span>
                    <button
                      v-else
                      type="button"
                      :aria-current="pageItem.value === currentPage ? 'page' : undefined"
                      :aria-label="`第 ${pageItem.value} 页`"
                      @click="goPage(pageItem.value)"
                    >{{ pageItem.value }}</button>
                  </template>
                </div>
                <span class="page-compact">{{ currentPage }} / {{ totalPages }}</span>
                <button
                  type="button"
                  :disabled="currentPage >= totalPages"
                  aria-label="下一页"
                  @click="goPage(currentPage + 1)"
                >下一页</button>
              </nav>
            </section>

            <div class="detail-column">
              <article
                v-if="selected"
                ref="detailRef"
                class="detail-panel"
                aria-label="选中的记录"
              >
                <header class="detail-head">
                  <div class="detail-head-main">
                    <div class="detail-tags">
                      <span class="year-chip">{{ selected.year || '年份未记录' }}</span>
                      <span class="type-chip">{{ typeLabel(selected.type, isDiffMode) }}</span>
                      <span v-if="provinceLabelOf(selected)">{{ provinceLabelOf(selected) }}</span>
                      <span v-if="levelLabel(selected.level)">{{ levelLabel(selected.level) }}</span>
                    </div>
                    <h2>{{ titleOf(selected) }}</h2>
                    <p v-if="selected.name || selected.beforeName || selected.afterName" class="detail-sub">
                      <span v-if="selected.name">{{ selected.name }}</span>
                      <span v-if="selected.beforeName || selected.afterName" class="detail-change">
                        {{ selected.beforeName || '未记录' }} → {{ selected.afterName || '未记录' }}
                      </span>
                    </p>
                    <details v-if="selected.code || selected.beforeCode || selected.afterCode" class="detail-technical">
                      <summary>查看代码等详细信息</summary>
                      <dl>
                        <template v-if="selected.code"><dt>代码</dt><dd><code>{{ selected.code }}</code></dd></template>
                        <template v-if="selected.beforeCode"><dt>变更前代码</dt><dd><code>{{ selected.beforeCode }}</code></dd></template>
                        <template v-if="selected.afterCode"><dt>变更后代码</dt><dd><code>{{ selected.afterCode }}</code></dd></template>
                        <template v-if="selected.level"><dt>层级</dt><dd>{{ levelLabel(selected.level) }}</dd></template>
                      </dl>
                    </details>
                  </div>
                  <div class="detail-actions">
                    <button class="copy-btn" type="button" @click="copySelectedLink">
                      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true">
                        <path d="M10 13.5a4 4 0 0 0 5.7 0l2.8-2.8a4 4 0 0 0-5.7-5.7L11.5 6.3" />
                        <path d="M14 10.5a4 4 0 0 0-5.7 0l-2.8 2.8a4 4 0 0 0 5.7 5.7l1.3-1.3" />
                      </svg>
                      {{ copyLabel }}
                    </button>
                    <span class="copy-status" role="status" aria-live="polite">{{ copyMessage }}</span>
                  </div>
                </header>

                <p v-if="!isDiffMode" class="detail-scope" role="note">
                  <strong>待核线索</strong>
                  部分历史线索尚待核对，请以原始公文为准。
                </p>

                <EventProvenance :event="selected" :view="isDiffMode ? 'diffs' : 'history'" />

                <div class="map-wrap">
                  <ChangeMap :event="selected" v-on="embedded ? { locate: forwardLocate } : {}" />
                </div>

                <section class="comparison-section" aria-label="前后对象对照">
                  <div class="section-heading">
                    <div>
                      <span class="section-kicker">前后对象</span>
                      <h3>变更前后的区划</h3>
                    </div>
                    <p>按索引记录定位，未定位的对象不显示边界。</p>
                  </div>

                  <div class="compare-grid">
                    <div
                      v-for="card in sideCards"
                      :key="card.key"
                      class="object-card"
                      :class="card.key"
                    >
                      <div class="object-card-head">
                        <span class="side-marker" aria-hidden="true"></span>
                        <div>
                          <span class="object-tag">{{ card.tag }}</span>
                          <h4>{{ card.displayName }}</h4>
                        </div>
                        <span class="status-pill" :class="{ off: !card.located }">
                          {{ card.located ? '已定位' : '未定位' }}
                        </span>
                      </div>

                      <PublicPropertyList
                        v-if="card.object"
                        class="object-properties"
                        :properties="card.properties"
                        label="公开属性"
                        :show-heading="false"
                      />

                      <p v-if="!card.located" class="object-notice">
                        {{ card.notice }}
                        <span v-if="card.indexNote" class="index-note">
                          索引记载：{{ card.indexNote }}（仅索引线索）
                        </span>
                      </p>

                      <div v-if="card.located" class="object-actions">
                        <a :href="card.editHref">修订此对象 ↗</a>
                      </div>
                    </div>
                  </div>

                  <div class="compare-entry">
                    <template v-if="compareHref">
                      <div>
                        <strong>双年对照</strong>
                        <p>
                          {{ selected.before.year }} 年 → {{ selected.after.year }} 年
                          · {{ levelLabel(selected.before.level) }}
                          · {{ selected.before.provinceName || selected.before.provinceCode }}
                        </p>
                      </div>
                      <a class="primary-link" :href="compareHref">查看双年对照 ↗</a>
                    </template>
                    <div v-else>
                      <strong>双年对照</strong>
                      <p>{{ compareNote }}</p>
                    </div>
                  </div>
                </section>

              </article>

              <div v-else class="detail-empty">
                <p>
                  <template v-if="embedded">从上方选择一条记录</template>
                  <template v-else>
                    <span class="hint-desktop">从左侧选择一条记录</span>
                    <span class="hint-mobile">从上方选择一条记录</span>
                  </template>
                  <br>查看边界地图、{{ isDiffMode ? '差异说明' : '公文依据' }}与前后对象。
                </p>
              </div>
            </div>
          </div>
        </template>
      </template>
    </div>

    <section
      v-if="timelineMounted"
      v-show="mode === 'revisions'"
      id="revisions-panel"
      role="tabpanel"
      aria-labelledby="changes-tab-revisions"
      class="timeline-panel"
    >
      <p class="timeline-context">
        <strong>时间线范围</strong>
        {{ selectedYear ? `当前选中记录为 ${selectedYear} 年。` : '未选中记录，展示全部年份。' }}
        以下为已采纳的协作修订，与历史变更、年度差异分别记录。
      </p>
      <RevisionTimeline :year="selectedYear" />
    </section>
  </div>
</template>

<style scoped>
.changes-page {
  max-width: 1240px;
  margin: 0 auto;
  padding: 32px 32px 80px;
  color: var(--color-text);
}

.local-research-errata {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 12px;
  margin: 0 0 12px;
  padding: 8px 12px;
  border: 1px dashed var(--color-accent);
  border-radius: 8px;
  background: #f2fbf9;
  color: var(--color-text-muted);
  font-size: 12.5px;
}

.local-research-errata-scope {
  overflow-wrap: anywhere;
}

.local-research-errata-link {
  display: inline-flex;
  align-items: center;
  min-height: 32px;
  padding: 0 12px;
  border-radius: 999px;
  background: var(--color-accent-strong);
  color: var(--color-accent-contrast);
  font-weight: 700;
  text-decoration: none;
}

.local-research-errata-link:hover {
  text-decoration: underline;
}

.local-research-errata-link:focus-visible {
  outline: 2px solid var(--color-accent-strong);
  outline-offset: 2px;
}

.page-header {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: 28px;
  margin-bottom: 22px;
}

.page-header h1 {
  font-size: clamp(30px, 3.4vw, 44px);
  letter-spacing: 0.02em;
}

.mode-tabs {
  display: flex;
  gap: 4px;
  margin-bottom: 20px;
  border-bottom: 1px solid var(--color-border);
  overflow-x: auto;
  scrollbar-width: none;
}

.mode-tabs::-webkit-scrollbar {
  display: none;
}

.mode-tab {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  flex: none;
  margin-bottom: -1px;
  padding: 11px 16px;
  border: 0;
  border-bottom: 2px solid transparent;
  background: transparent;
  color: var(--color-text-muted);
  font: inherit;
  font-size: 14px;
  font-weight: 600;
  white-space: nowrap;
  cursor: pointer;
  transition: color 0.18s ease, border-color 0.18s ease;
}

.mode-tab:hover {
  color: var(--color-text);
}

.mode-tab.active {
  color: var(--color-accent-strong);
  border-bottom-color: var(--color-accent);
}

.tab-count {
  display: inline-grid;
  place-items: center;
  min-width: 22px;
  height: 20px;
  padding: 0 6px;
  border-radius: 10px;
  background: #edf3f0;
  color: var(--color-text-muted);
  font-size: 11px;
  font-weight: 600;
}

.mode-tab.active .tab-count {
  background: #dff0ec;
  color: var(--color-accent-strong);
}

.filters {
  display: grid;
  grid-template-columns: minmax(200px, 1fr) 132px auto;
  align-items: end;
  gap: 12px;
  padding: 16px 18px;
  border: 1px solid var(--color-border);
  border-radius: 10px;
  background: var(--color-surface-raised);
  box-shadow: var(--shadow-soft);
}

.more-filters {
  grid-column: 1 / -1;
  min-width: 0;
}

.more-filters summary {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: var(--color-accent-strong);
  font-size: 12px;
  font-weight: 600;
  list-style: none;
  cursor: pointer;
}

.more-filters summary::-webkit-details-marker {
  display: none;
}

.more-filters summary::before {
  color: #8aa09d;
  content: "▸";
  font-size: 11px;
}

.more-filters[open] summary::before {
  content: "▾";
}

.filter-count {
  padding: 1px 6px;
  border-radius: 999px;
  background: #eef7f4;
  color: var(--color-accent-strong);
  font-size: 10px;
  font-weight: 600;
}

.more-fields {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
  margin-top: 10px;
  padding-top: 12px;
  border-top: 1px dashed #e3ebe6;
}

.sr-only {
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

.hint-mobile {
  display: none;
}

.detail-technical {
  margin-top: 8px;
  color: var(--color-text-muted);
  font-size: 11px;
  line-height: 1.6;
}

.detail-technical summary {
  color: var(--color-accent-strong);
  font-weight: 600;
  cursor: pointer;
}

.detail-technical dl {
  display: grid;
  grid-template-columns: auto 1fr;
  gap: 3px 10px;
  margin: 6px 0 0;
}

.detail-technical dt {
  color: #8a9c99;
}

.detail-technical dd {
  margin: 0;
  overflow-wrap: anywhere;
}

.detail-technical code {
  font-family: var(--font-mono);
  font-size: 11px;
}

.field {
  display: grid;
  gap: 5px;
  min-width: 0;
}

.field > span {
  color: var(--color-text-muted);
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.04em;
}

.field select,
.field input {
  width: 100%;
  min-height: 40px;
  padding: 8px 12px;
  border: 1px solid #d9e2dd;
  border-radius: 6px;
  background: #fbfcfa;
  color: var(--color-text);
  font: inherit;
  font-size: 13px;
  transition: border-color 0.18s ease, box-shadow 0.18s ease, background 0.18s ease;
}

.field select:focus,
.field input:focus {
  border-color: var(--color-accent);
  background: var(--color-surface-raised);
}

/* 键盘焦点必须可见：旧规则在 :focus 上 outline:none 且仅留 0.1 透明光晕，
   键盘用户看不到焦点。改为 :focus-visible 统一描边（与 ui/UiSelect 一致），
   鼠标点击文本框仍会进入 focus-visible（文本输入始终需要指示），不影响布局。 */
.field select:focus-visible,
.field input:focus-visible {
  outline: var(--focus-ring-width) solid var(--color-focus-ring);
  outline-offset: var(--focus-ring-offset);
}

.search-box {
  position: relative;
}

.search-box svg {
  position: absolute;
  top: 50%;
  left: 12px;
  width: 16px;
  height: 16px;
  transform: translateY(-50%);
  color: #8aa09d;
  pointer-events: none;
}

.search-box input {
  padding-left: 36px;
}

.search-box input::-webkit-search-cancel-button {
  cursor: pointer;
}

.clear-filters {
  min-height: 40px;
  padding: 0 14px;
  border: 1px solid #d9e2dd;
  border-radius: 6px;
  background: var(--color-surface-raised);
  color: var(--color-accent-strong);
  font: inherit;
  font-size: 12px;
  font-weight: 600;
  white-space: nowrap;
  cursor: pointer;
}

.clear-filters:hover {
  border-color: #bfd9d3;
  background: #f1f8f5;
}

.scope-note {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  margin: 12px 0 0;
  padding: 10px 13px;
  border-left: 2px solid #c58a3e;
  border-radius: 0 6px 6px 0;
  background: #fcf8f0;
  color: var(--color-text-muted);
  font-size: 12px;
  line-height: 1.7;
}

.scope-note strong {
  flex: none;
  color: #8a5a20;
  font-weight: 700;
}

.share-notice {
  margin: 12px 0 0;
  padding: 10px 13px;
  border: 1px solid #ebd6b5;
  border-left: 3px solid #c58a3e;
  border-radius: 6px;
  background: #fcf8f0;
  color: #6f4c22;
  font-size: 12px;
  line-height: 1.7;
  overflow-wrap: anywhere;
}

.detail-scope {
  margin-top: 14px;
  padding: 10px 13px;
  border-left: 2px solid #c58a3e;
  border-radius: 0 6px 6px 0;
  background: #fcf8f0;
  color: var(--color-text-muted);
  font-size: 12px;
  line-height: 1.7;
  overflow-wrap: anywhere;
}

.detail-scope strong {
  margin-right: 6px;
  color: #8a5a20;
  font-weight: 700;
}

.results-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin: 17px 2px 10px;
  color: var(--color-text-muted);
  font-size: 12px;
}

.results-bar strong {
  color: var(--color-text);
  font-size: 13px;
  font-weight: 700;
}

.workspace {
  display: grid;
  grid-template-columns: minmax(300px, 380px) minmax(0, 1fr);
  align-items: start;
  gap: 20px;
}

.list-panel {
  padding: 10px;
  border: 1px solid var(--color-border);
  border-radius: 10px;
  background: var(--color-surface-raised);
  box-shadow: var(--shadow-soft);
  scroll-margin-top: calc(var(--header-h) + 16px);
}

.event-list {
  display: grid;
  gap: 6px;
  margin: 0;
  padding: 0;
  list-style: none;
}

.event-card {
  display: block;
  width: 100%;
  padding: 13px 14px;
  border: 1px solid transparent;
  border-radius: 8px;
  background: transparent;
  color: inherit;
  font: inherit;
  text-align: left;
  cursor: pointer;
  transition: background 0.16s ease, border-color 0.16s ease;
}

.event-card:hover {
  border-color: #e4ece8;
  background: #f7faf8;
}

.event-card.selected {
  border-color: #b9dad2;
  background: #f0f8f5;
  box-shadow: inset 3px 0 0 var(--color-accent);
}

.event-card-top {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 7px;
}

.year-chip,
.type-chip {
  display: inline-flex;
  align-items: center;
  padding: 2px 7px;
  border-radius: 4px;
  font-size: 11px;
  line-height: 1.5;
  white-space: nowrap;
}

.year-chip {
  background: #e3f1ed;
  color: var(--color-accent-strong);
  font-weight: 700;
  letter-spacing: 0.02em;
}

.type-chip {
  background: #f6efe3;
  color: #7a5a2c;
  font-weight: 600;
}

.locator-warn {
  margin-left: auto;
  padding: 2px 6px;
  border-radius: 4px;
  background: #fcf5e9;
  color: #9a6b32;
  font-size: 10px;
  line-height: 1.5;
  white-space: nowrap;
}

.event-card > strong {
  display: -webkit-box;
  overflow: hidden;
  color: var(--color-text);
  font-family: var(--font-serif);
  font-size: 16px;
  font-weight: 600;
  line-height: 1.45;
  overflow-wrap: anywhere;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
}

.event-transition {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 7px;
  color: var(--color-text-secondary);
  font-size: 12px;
  line-height: 1.5;
}

.event-transition i,
.event-codes i {
  color: #a0b2ad;
  font-style: normal;
}

.event-transition span {
  overflow-wrap: anywhere;
}

.event-codes {
  display: flex;
  align-items: center;
  gap: 5px;
  margin-top: 4px;
  color: #94a6a2;
  font-size: 10px;
}

.event-codes code {
  color: #6d8580;
  font-family: var(--font-mono);
  font-size: 10px;
}

.event-meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px 8px;
  margin-top: 8px;
  color: #879a97;
  font-size: 11px;
}

.event-meta span + span::before {
  margin-right: 8px;
  color: #b9c6c2;
  content: "·";
}

.event-meta code {
  color: #708984;
  font-family: var(--font-mono);
  font-size: 10px;
}

.pagination {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  margin-top: 8px;
  padding: 12px 4px 4px;
  border-top: 1px solid #eef2ef;
}

.pagination button {
  min-height: 32px;
  padding: 0 10px;
  border: 1px solid #dce6e1;
  border-radius: 5px;
  background: var(--color-surface-raised);
  color: var(--color-text-secondary);
  font: inherit;
  font-size: 11px;
  font-weight: 600;
  white-space: nowrap;
  cursor: pointer;
}

.pagination button:hover:not(:disabled) {
  border-color: #bcd8d1;
  background: #f3f9f6;
  color: var(--color-accent-strong);
}

.pagination button:disabled {
  opacity: 0.4;
  cursor: default;
}

.page-numbers {
  display: flex;
  align-items: center;
  gap: 4px;
}

.page-numbers button {
  min-width: 30px;
  padding: 0 6px;
}

.page-numbers button[aria-current="page"] {
  border-color: var(--color-accent);
  background: var(--color-accent);
  color: var(--color-accent-contrast);
}

.page-ellipsis {
  padding: 0 2px;
  color: #9aada8;
  font-size: 12px;
}

.page-compact {
  display: none;
  color: var(--color-text-muted);
  font-size: 12px;
  white-space: nowrap;
}

.detail-column {
  min-width: 0;
}

.detail-panel {
  min-width: 0;
  padding: 24px;
  border: 1px solid var(--color-border);
  border-radius: 10px;
  background: var(--color-surface-raised);
  box-shadow: var(--shadow-soft);
  scroll-margin-top: calc(var(--header-h) + 16px);
}

.detail-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 18px;
  margin-bottom: 18px;
}

.detail-head-main {
  flex: 1 1 280px;
  min-width: 0;
}

.detail-tags {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 7px;
  margin-bottom: 10px;
  color: var(--color-text-muted);
  font-size: 11px;
}

.detail-head h2 {
  font-size: clamp(21px, 2vw, 26px);
  line-height: 1.35;
  overflow-wrap: anywhere;
}

.detail-sub {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px 10px;
  margin-top: 7px;
  color: var(--color-text-muted);
  font-size: 13px;
}

.detail-change {
  color: var(--color-text-secondary);
}

.detail-sub code {
  padding: 1px 6px;
  border-radius: 4px;
  background: #f2f8f6;
  color: var(--color-accent-strong);
  font-family: var(--font-mono);
  font-size: 12px;
}

.detail-actions {
  display: flex;
  flex: 0 0 auto;
  flex-direction: column;
  align-items: flex-end;
  gap: 4px;
}

.copy-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  min-height: 38px;
  padding: 0 13px;
  border: 1px solid #cfe2dc;
  border-radius: 6px;
  background: var(--color-surface-raised);
  color: var(--color-accent-strong);
  font: inherit;
  font-size: 12px;
  font-weight: 600;
  white-space: nowrap;
  cursor: pointer;
}

.copy-btn:hover {
  border-color: #a9d0c7;
  background: #f1f8f5;
}

.copy-btn svg {
  width: 14px;
  height: 14px;
}

.copy-status {
  min-height: 16px;
  color: var(--color-accent-strong);
  font-size: 11px;
  text-align: right;
}

.section-kicker {
  display: block;
  margin-bottom: 4px;
  color: var(--color-accent-strong);
  font-size: 10px;
  font-weight: 700;
  letter-spacing: 0.14em;
}

.map-wrap {
  margin-top: 18px;
}

.comparison-section {
  margin-top: 22px;
}

.section-heading {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px 16px;
  margin-bottom: 12px;
}

.section-heading h3 {
  margin-top: 2px;
  font-size: 18px;
}

.section-heading > p {
  max-width: 320px;
  color: var(--color-text-muted);
  font-size: 11px;
  line-height: 1.6;
}

.compare-grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 12px;
}

.object-card {
  min-width: 0;
  padding: 15px;
  border: 1px solid #e5e8e2;
  border-radius: 9px;
  background: #fcfdfb;
}

.object-card.before {
  border-top: 2px solid #d49a72;
}

.object-card.after {
  border-top: 2px solid #68b3a7;
}

.object-card-head {
  display: flex;
  align-items: flex-start;
  gap: 10px;
}

.side-marker {
  flex: none;
  width: 8px;
  height: 8px;
  margin-top: 6px;
  border-radius: 50%;
  background: #cf8056;
}

.object-card.after .side-marker {
  background: var(--color-accent);
}

.object-card-head > div {
  flex: 1;
  min-width: 0;
}

.object-tag {
  display: block;
  margin-bottom: 2px;
  color: var(--color-text-muted);
  font-size: 10px;
  font-weight: 700;
  letter-spacing: 0.1em;
}

.object-card h4 {
  font-size: 17px;
  font-weight: 600;
  line-height: 1.4;
  overflow-wrap: anywhere;
}

.status-pill {
  flex: none;
  padding: 2px 7px;
  border-radius: 999px;
  background: #e6f3ef;
  color: var(--color-accent-strong);
  font-size: 10px;
  font-weight: 600;
  line-height: 1.5;
  white-space: nowrap;
}

.status-pill.off {
  background: #f7efe3;
  color: #8a6332;
}

.object-code {
  display: inline-block;
  margin-top: 4px;
  color: var(--color-accent-strong);
  font-family: var(--font-mono);
  font-size: 11px;
}

.object-properties {
  margin-top: 11px;
  padding-top: 10px;
  border-top: 1px dashed #e6ece6;
}

.object-meta {
  display: grid;
  grid-template-columns: auto 1fr;
  gap: 4px 10px;
  margin: 11px 0 0;
  padding-top: 10px;
  border-top: 1px dashed #e6ece6;
  font-size: 12px;
}

.object-meta dt {
  color: #8a9c99;
  font-size: 11px;
}

.object-meta dd {
  margin: 0;
  color: var(--color-text-secondary);
  overflow-wrap: anywhere;
}

.object-details {
  margin-top: 10px;
  color: var(--color-text-muted);
  font-size: 11px;
  line-height: 1.6;
}

.object-details summary {
  color: var(--color-accent-strong);
  cursor: pointer;
}

.object-details div {
  margin-top: 5px;
  overflow-wrap: anywhere;
}

.empty-year {
  display: block;
  margin-top: 12px;
}

.empty-year select {
  margin-left: 8px;
  padding: 6px 8px;
  border: 1px solid #d9e2dd;
  border-radius: 6px;
  background: var(--color-surface-raised);
  color: var(--color-text);
  font: inherit;
}

.object-notice {
  margin-top: 10px;
  padding-top: 10px;
  border-top: 1px dashed #e6ece6;
  color: #8a6332;
  font-size: 12px;
  line-height: 1.65;
}

.index-note {
  display: block;
  margin-top: 4px;
  color: var(--color-text-muted);
  font-size: 11px;
}

.object-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 12px;
}

.object-actions a {
  display: inline-flex;
  align-items: center;
  min-height: 34px;
  padding: 0 10px;
  border: 1px solid #d6e5df;
  border-radius: 5px;
  color: var(--color-accent-strong);
  font-size: 12px;
  font-weight: 600;
}

.object-actions a:hover {
  border-color: #b8d7cf;
  background: #eff7f4;
}

.compare-entry {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px 14px;
  margin-top: 12px;
  padding: 13px 15px;
  border: 1px solid #e1ebe3;
  border-radius: 9px;
  background: #f4f8f5;
}

.compare-entry strong {
  display: block;
  color: var(--color-text);
  font-size: 13px;
}

.compare-entry p {
  margin-top: 2px;
  color: var(--color-text-muted);
  font-size: 12px;
  line-height: 1.6;
}

.primary-link {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-height: 36px;
  padding: 0 14px;
  border-radius: 6px;
  background: var(--color-accent);
  color: var(--color-accent-contrast);
  font-size: 12px;
  font-weight: 700;
  white-space: nowrap;
}

.primary-link:hover {
  background: var(--color-accent-strong);
  color: var(--color-accent-contrast);
}

.detail-empty {
  display: grid;
  place-items: center;
  min-height: 360px;
  padding: 24px;
  border: 1px dashed #d9e3dd;
  border-radius: 10px;
  background: rgba(255, 255, 255, 0.5);
  color: var(--color-text-muted);
  font-size: 13px;
  line-height: 1.8;
  text-align: center;
}

.state-card {
  padding: 48px 24px;
  border: 1px solid var(--color-border);
  border-radius: 10px;
  background: var(--color-surface-raised);
  box-shadow: var(--shadow-soft);
  color: var(--color-text-muted);
  font-size: 13px;
  text-align: center;
}

.state-card h2 {
  margin-bottom: 6px;
  color: var(--color-text);
  font-size: 20px;
}

.state-card p {
  line-height: 1.7;
}

.state-icon {
  display: grid;
  place-items: center;
  width: 42px;
  height: 42px;
  margin: 0 auto 14px;
  border-radius: 50%;
  background: #eff6f3;
  color: var(--color-accent);
  font-size: 18px;
}

.spinner {
  width: 26px;
  height: 26px;
  margin: 0 auto 12px;
  border: 2px solid #dcebe6;
  border-top-color: var(--color-accent);
  border-radius: 50%;
  animation: spin 0.8s linear infinite;
}

.state-action {
  min-height: 36px;
  margin-top: 14px;
  padding: 0 14px;
  border: 1px solid #cfe2dc;
  border-radius: 6px;
  background: var(--color-surface-raised);
  color: var(--color-accent-strong);
  font: inherit;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
}

.state-action:hover {
  border-color: #a9d0c7;
  background: #f1f8f5;
}

.timeline-panel {
  scroll-margin-top: calc(var(--header-h) + 16px);
}

.timeline-context {
  margin-bottom: 14px;
  padding: 10px 13px;
  border-left: 2px solid #c58a3e;
  border-radius: 0 6px 6px 0;
  background: #fcf8f0;
  color: var(--color-text-muted);
  font-size: 12px;
  line-height: 1.7;
}

.timeline-context strong {
  margin-right: 8px;
  color: #8a5a20;
  font-weight: 700;
}

@keyframes spin {
  to {
    transform: rotate(360deg);
  }
}

@media (prefers-reduced-motion: reduce) {
  .spinner {
    animation: none;
  }

  .event-card,
  .mode-tab,
  .field select,
  .field input {
    transition: none;
  }
}

@media (max-width: 980px) {
  .filters {
    grid-template-columns: minmax(160px, 1fr) 132px auto;
  }

  .clear-filters {
    justify-self: start;
  }

  .workspace {
    grid-template-columns: 310px minmax(0, 1fr);
    gap: 16px;
  }
}

@media (max-width: 860px) {
  .changes-page {
    padding: 24px 20px 64px;
  }

  .workspace {
    grid-template-columns: 1fr;
  }

  .detail-panel {
    padding: 20px;
  }
}

@media (max-width: 640px) {
  .changes-page {
    padding: 20px 16px 56px;
  }

  .page-header {
    margin-bottom: 18px;
  }

  .mode-tab {
    padding: 11px 12px;
    font-size: 13px;
  }

  .filters {
    grid-template-columns: minmax(0, 1fr) 112px;
    gap: 10px;
    padding: 14px;
  }

  .clear-filters {
    grid-column: 1 / -1;
    justify-self: start;
  }

  .more-fields {
    grid-template-columns: 1fr;
  }

  .hint-desktop {
    display: none;
  }

  .hint-mobile {
    display: inline;
  }

  .scope-note {
    flex-direction: column;
    gap: 3px;
  }

  .results-bar {
    margin-top: 14px;
  }

  .detail-panel {
    padding: 18px 16px;
  }

  .detail-head {
    gap: 12px;
  }

  .detail-actions {
    align-items: flex-start;
    width: 100%;
  }

  .copy-status {
    text-align: left;
  }

  .compare-grid {
    grid-template-columns: 1fr;
  }

  .section-heading > p {
    max-width: none;
  }
}

@media (max-width: 450px) {
  .filters {
    grid-template-columns: minmax(0, 1fr) 104px;
  }

  .clear-filters {
    grid-column: 1 / -1;
  }

  .page-numbers {
    display: none;
  }

  .page-compact {
    display: inline;
  }

  .event-card {
    padding: 12px;
  }

  .detail-tags {
    gap: 5px;
  }

  .copy-btn {
    width: 100%;
  }

  .object-actions a {
    flex: 1 1 auto;
    justify-content: center;
  }
}
/* 嵌入地图工作台时按容器宽度排列，独立页面保留原布局。 */
.changes-page--embedded {
  width: 100%;
  min-width: 0;
  max-width: none;
  padding: 12px;
  container-type: inline-size;
}

.changes-page--embedded .mode-tabs { margin-bottom: 12px; }
.changes-page--embedded .mode-tab { padding: 9px 10px; font-size: 12px; }
.changes-page--embedded .filters {
  grid-template-columns: minmax(0, 1fr) 116px;
  gap: 8px;
  padding: 11px;
  box-shadow: none;
}
.changes-page--embedded .clear-filters { grid-column: 1 / -1; justify-self: start; }
.changes-page--embedded .more-fields { grid-template-columns: 1fr; }
.changes-page--embedded .workspace { grid-template-columns: minmax(0, 1fr); gap: 12px; }
.changes-page--embedded .list-panel,
.changes-page--embedded .detail-panel { padding: 12px; box-shadow: none; }
.changes-page--embedded .event-list { max-height: 360px; overflow-y: auto; }
.changes-page--embedded .event-card { padding: 10px; }
.changes-page--embedded .detail-head h2 { font-size: 20px; }
.changes-page--embedded .compare-grid { grid-template-columns: minmax(0, 1fr); }
.changes-page--embedded .state-card { padding: 24px 12px; }
.changes-page--embedded .page-numbers { display: none; }
.changes-page--embedded .page-compact { display: inline; }
.changes-page--embedded .object-actions button {
  min-height: 34px;
  padding: 0 10px;
  border: 1px solid #d6e5df;
  border-radius: 5px;
  background: var(--color-surface-raised);
  color: var(--color-accent-strong);
  font: inherit;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
}
.changes-page--embedded .object-actions button:hover { background: #eff7f4; }
.changes-page--embedded :deep(.layers) { grid-template-columns: minmax(0, 1fr); padding: 0 12px 12px; }
.changes-page--embedded :deep(.heading) { padding: 14px 12px 10px; }
.changes-page--embedded :deep(.map-frame) { margin: 0 12px; }
.changes-page--embedded :deep(.note) { margin: 10px 12px 14px; }
@container (max-width: 300px) {
  .changes-page--embedded .filters { grid-template-columns: minmax(0, 1fr); }
  .changes-page--embedded .clear-filters { grid-column: auto; }
}
</style>
