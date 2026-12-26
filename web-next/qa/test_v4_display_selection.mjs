/*
 * V4 display-only prefecture carrier selection/search/counterpart guards.
 *
 * Covers the 212 registered "仅填色" prefecture carriers (displayCarriers.js):
 * - carriers stay in features / map scenes / exports (no whole-layer filtering);
 * - excluded from Atlas local+remote search, selection, detail/edit, deep links,
 *   address-bar featureId restore and map double-click drill;
 * - excluded from Compare selection / detail / same-code counterpart matching and
 *   rendered as non-interactive decorative paths (no focusable fake buttons);
 * - only exact (year, level=prefecture, registered featureId) matches; missing or
 *   conflicting fields fail closed; cross-year ordinary divisions, same-code
 *   ordinary prefectures, and catalogue-only regression behavior stay unchanged.
 *
 * No browser, network, build, or private data required.
 * Run: node --test qa/test_v4_display_selection.mjs
 */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import vm from 'node:vm'
import { ref, computed, watch, nextTick } from 'vue'
import {
  DISPLAY_ONLY_PREFECTURE_BY_YEAR,
  isDisplayOnlyPrefecture
} from '../src/atlas/displayCarriers.js'

const ATLAS_URL = new URL('../src/views/Atlas.vue', import.meta.url)
const COMPARE_URL = new URL('../src/views/Compare.vue', import.meta.url)
const ATLAS = fs.readFileSync(ATLAS_URL, 'utf8')
const COMPARE = fs.readFileSync(COMPARE_URL, 'utf8')
const ATLAS_SCRIPT = ATLAS.match(/<script setup>([\s\S]*?)<\/script>/)?.[1] || ''
const COMPARE_SCRIPT = COMPARE.match(/<script setup>([\s\S]*?)<\/script>/)?.[1] || ''
const ATLAS_TEMPLATE = ATLAS.match(/<template>([\s\S]*)<\/template>/)?.[1] || ''
const COMPARE_TEMPLATE = COMPARE.match(/<template>([\s\S]*)<\/template>/)?.[1] || ''

const CARRIER_1980 = DISPLAY_ONLY_PREFECTURE_BY_YEAR[1980][0]
const CARRIER_1980_B = DISPLAY_ONLY_PREFECTURE_BY_YEAR[1980][1]
const CARRIER_1980_C = DISPLAY_ONLY_PREFECTURE_BY_YEAR[1980][2]
const CARRIER_1997 = DISPLAY_ONLY_PREFECTURE_BY_YEAR[1997][0]
const REAL_ID = 'c'.repeat(64)
const CATALOGUE_ID = 'e'.repeat(64)
const ROOT = 'a'.repeat(64)
const PROVINCE = '340000'

const GEO = {
  type: 'Polygon',
  coordinates: [[[116, 31], [118, 31], [118, 33], [116, 33], [116, 31]]]
}

function compareFeature({ id, year = 1980, level = 'prefecture', code = '340100', name = '普通地级', kind = '地区', props = undefined }) {
  return {
    type: 'Feature',
    properties: props === undefined
      ? { featureId: id, code, name, level, provinceCode: PROVINCE, provinceName: '安徽省', year, kind }
      : props,
    geometry: GEO
  }
}

function atlasFeature({ id, year = 1980, level = 'prefecture', code = '340100', name = '普通地级', kind = '地区', props = undefined }) {
  return {
    featureId: id,
    code,
    name,
    level,
    provinceCode: PROVINCE,
    year,
    kind,
    properties: props === undefined
      ? { featureId: id, code, name, level, provinceCode: PROVINCE, year, kind }
      : props,
    geometry: null
  }
}

function makeCountsPayload(year) {
  return {
    ok: true,
    year: Number(year),
    rootVersion: ROOT,
    levelCounts: { year: Number(year), province: 1, prefecture: 2, county: 0, total: 3 },
    catalogueOnly: { province: 0, prefecture: 0, county: 0, total: 0 },
    scope000000: { province: 0, prefecture: 0, county: 0, total: 0 }
  }
}

async function waitFor(predicate, label = 'condition', timeoutMs = 3000) {
  const deadline = Date.now() + timeoutMs
  while (!predicate()) {
    if (Date.now() > deadline) throw new Error(`Timed out waiting for ${label}`)
    await new Promise((resolve) => setTimeout(resolve, 2))
  }
}

function createAtlas(initialUrl, { features = [], catalogueOnlyIds = [] } = {}) {
  const script = ATLAS_SCRIPT.replace(/^import[\s\S]*?from\s+['"][^'"]+['"];?[ \t]*$/gm, '')
  const u = new URL(initialUrl, 'http://localhost')
  const loc = { pathname: u.pathname, search: u.search }
  const location = {
    get pathname() { return loc.pathname },
    get search() { return loc.search },
    get origin() { return 'http://localhost' },
    get href() { return `http://localhost${loc.pathname}${loc.search}` }
  }
  const windowMock = {
    location,
    history: {
      state: null,
      replaceState(state, _title, next) {
        this.state = state
        const n = new URL(next, 'http://localhost')
        loc.pathname = n.pathname
        loc.search = n.search
      }
    },
    addEventListener() {},
    removeEventListener() {},
    dispatchEvent() { return true },
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
    scrollTo() {}, pageYOffset: 0, innerWidth: 1440, innerHeight: 900
  }
  const lifecycle = { mounted: [], unmounted: [] }
  const sceneInputs = []
  const fetchCalls = []
  const host = {
    ref,
    computed,
    watch,
    nextTick,
    onMounted: (fn) => lifecycle.mounted.push(fn),
    onBeforeUnmount: (fn) => lifecycle.unmounted.push(fn),
    window: windowMock, URL, URLSearchParams, AbortController,
    CustomEvent: class CustomEvent { constructor(type, init) { this.type = type; this.detail = init?.detail } },
    setTimeout, clearTimeout, console,
    isDisplayOnlyPrefecture,
    FALLBACK_YEARS: [1980, 1997],
    fetch: async () => ({ ok: true, status: 200, async json() { return { results: [] } } }),
    fetchCatalog: async (requestedYear) => ({
      year: Number(requestedYear) || 1980,
      sourceYear: Number(requestedYear) || 1980,
      inherited: false,
      levels: {
        province: [{ code: PROVINCE, name: '安徽省', count: 1, bbox: [114, 29, 119, 35] }],
        prefecture: [{ code: PROVINCE, name: '安徽省', count: 2, bbox: [114, 29, 119, 35] }],
        county: []
      }
    }),
    fetchReviews: async () => [],
    fetchYears: async () => [1980, 1997],
    fetchNativeLevelCounts: async (requestedYear) => makeCountsPayload(requestedYear),
    prepareNativeFeatures: async () => ({
      ok: true, rootVersion: ROOT, scope: 'full-v4', fullCoverage: true,
      partial: false, previewOnly: false, coverage: null, overlay: null
    }),
    isAbortError: (error) => Boolean(error && (error.aborted || error.name === 'AbortError')),
    nativeAvailableYears: () => [1980, 1997],
    nativeAllowsCompleteScopeAll: (meta) => Boolean(meta && meta.fullCoverage === true),
    qualityNotices: () => [],
    normalizeDrillLevel: (value) => {
      const v = String(value || '').toLowerCase()
      return v === 'province' || v === 'prefecture' || v === 'county' ? v : ''
    },
    nextDrillLevel: (value) => value === 'province' ? 'prefecture' : value === 'prefecture' ? 'county' : '',
    drillLevelLabel: (value) => value === 'province' ? '省级' : value === 'prefecture' ? '地级' : '县级',
    drillReturnTarget: () => null,
    resolveDrillFeatures: (list) => ({ features: Array.isArray(list) ? list : [], binding: 'none', notice: '', frameFeature: null }),
    createParentRelationLoader: () => ({ load: async () => null, clearCache() {} }),
    PUBLIC_FEATURE_FIELDS: [],
    PUBLIC_FEATURE_LABELS: {},
    formatPublicValue: (value) => String(value == null ? '' : value),
    pickPublicProperties: (properties) => properties || {},
    buildScene: (list) => {
      const input = Array.isArray(list) ? list : []
      sceneInputs.push(input.map((item) => item.featureId))
      return { bbox: null, items: input.map((item) => ({ id: item.featureId, feature: item })) }
    },
    project: () => [0, 0],
    geometryGate: () => false,
    isGeometryProposal: () => false,
    looksLikeGeometry: () => false,
    proposalFeatureId: () => '',
    fetchNativeFeatures: async (params = {}) => {
      const record = {
        year: Number(params.year),
        level: String(params.level),
        province: String(params.province),
        featureId: params.featureId == null ? '' : String(params.featureId)
      }
      fetchCalls.push(record)
      const scoped = record.featureId
        ? features.filter((item) => item.featureId === record.featureId)
        : (record.year === 1980 && record.level === 'prefecture' ? features : [])
      return {
        year: record.year,
        level: record.level,
        province: record.province,
        features: scoped,
        precision: 'native',
        reviewedOverlay: null,
        catalogueOnlyIds: record.year === 1980 && record.level === 'prefecture' ? catalogueOnlyIds.slice() : [],
        warnings: [],
        historicalReference: false,
        precisionNote: '',
        rejected: false,
        rootVersion: ROOT,
        scope: 'full-v4',
        fullCoverage: true,
        partial: false,
        previewOnly: false,
        coverage: null,
        overlay: null
      }
    }
  }
  host.__lifecycle = lifecycle
  const context = vm.createContext(host)
  const expose = `\n;globalThis.__atlas = {
    boot, loadFeatures,
    unmount: () => { for (const fn of __lifecycle.unmounted) fn() },
    state: {
      year, level, province, featureId, features, featuresLoading, featuresKey,
      get pendingFeatureId() { return pendingFeatureId },
      get pendingFocus() { return pendingFocus },
      searchQuery, searchResults,
      searchRemoteResults, searchRemoteQuery, searchRemoteYear,
      visibleFeatures, selectableFeatures, selected, items, editHref,
      detailVisible, drillParent, drillStack, hoverId
    },
    actions: { selectFeature, onMapDrill, onPopState, selectSearchResult, clearSelection }
  };`
  vm.runInContext(script + expose, context, { filename: 'Atlas.vue#script-setup' })
  const api = context.__atlas
  return {
    api,
    state: api.state,
    sceneInputs,
    fetchCalls,
    urlSearch: () => loc.search,
    setUrlSearch(next) { loc.search = next },
    async settle() {
      await api.boot()
      await waitFor(() => !api.state.featuresLoading.value && Boolean(api.state.featuresKey.value), 'Atlas features settle')
    }
  }
}

function makeCompareHarness() {
  const script = COMPARE_SCRIPT.replace(/^import[\s\S]*?from\s+['"][^'"]+['"];?[ \t]*$/gm, '')
  const loc = { search: '?year=1980&to=1980&province=340000&level=prefecture', href: 'http://localhost/compare/' }
  const windowMock = {
    location: loc,
    history: {
      state: null,
      replaceState(state, _title, url) {
        this.state = state
        const next = new URL(String(url), 'http://localhost')
        loc.href = next.href
        loc.search = next.search
      }
    },
    addEventListener() {},
    removeEventListener() {},
    dispatchEvent() { return true }
  }
  const apiCalls = []
  const atlasApiStub = new Proxy({}, {
    get: (_target, key) => async (...args) => {
      apiCalls.push(String(key))
      if (key === 'prepareNativeFeatures') return { rootVersion: ROOT }
      if (key === 'fetchCatalog') return { year: 1980, sourceYear: 1980, inherited: false, levels: { province: [], prefecture: [], county: [] } }
      throw new Error(`unexpected api call ${String(key)} ${args.length}`)
    }
  })
  const mocks = {
    computed: (fn) => ({ get value() { return fn() } }),
    ref: (value) => ({ value }),
    shallowRef: (value) => ({ value }),
    watch: () => () => {},
    onMounted() {},
    onBeforeUnmount() {},
    nextTick: () => Promise.resolve(),
    toRaw: (value) => value,
    atlasApi: atlasApiStub,
    project: (lon, lat) => (Array.isArray(lon) ? [Number(lon[0]), Number(lon[1])] : [Number(lon), Number(lat)]),
    maritimePaths: () => [],
    maritimeSegments: [],
    pickPublicProperties: (properties) => properties || {},
    PUBLIC_FEATURE_FIELDS: [],
    getRememberedYear: () => null,
    latestYear: (list) => list[list.length - 1],
    loadYearOptions: async () => ({ ok: true, options: [1980] }),
    mergeYearOptions: (list, preserved) => [...new Set([...(list || []), ...(preserved || [])].filter(Number.isInteger))].sort((a, b) => a - b),
    preservedYearOptions: (a, b) => [a, b].filter(Number.isInteger),
    rememberSuccessfulYear: () => {},
    validYearValue: (value) => {
      if (value === null || value === undefined || value === '') return null
      const n = Number(value)
      return Number.isInteger(n) && n >= 1949 && n <= 2026 ? n : null
    },
    yearAvailabilityErrorText: (_error, fallback) => fallback || '年份列表暂不可用',
    isDisplayOnlyPrefecture,
    window: windowMock,
    URLSearchParams,
    URL,
    AbortController,
    ResizeObserver: class { observe() {} disconnect() {} },
    setTimeout,
    clearTimeout,
    CustomEvent: class CustomEvent { constructor(type, init) { this.type = type; this.detail = init?.detail } },
    fetch: async (url) => { throw new Error(`unexpected fetch ${String(url)}`) }
  }
  const factory = new Function(...Object.keys(mocks), `${script}\nreturn {
    data, sides, selected, counterpart, shapes, selectableShapes, displayOnlyShapes,
    labels, selectFeature, isShapeSelected, counterpartProps, selectedProps
  };`)
  const component = factory(...Object.values(mocks))
  return { ...component, apiCalls }
}

// ---------------------------------------------------------------------------
// Static wiring
// ---------------------------------------------------------------------------
test('Atlas/Compare reuse the shared helper and keep carriers drawn but out of selection paths', () => {
  assert.match(ATLAS_SCRIPT, /import \{ isDisplayOnlyPrefecture \} from '\.\.\/atlas\/displayCarriers\.js'/)
  assert.match(ATLAS_SCRIPT, /function isDisplayOnlyCarrierFeature\(feature\) \{[\s\S]*?return isDisplayOnlyPrefecture\(feature\)/)
  assert.doesNotMatch(ATLAS_SCRIPT, /typeof isDisplayOnlyPrefecture/, 'must not silently bypass the shared classifier')
  assert.match(ATLAS_SCRIPT, /function isSelectableFeature\(feature\) \{[\s\S]*?!isDisplayOnlyCarrierFeature\(feature\)/)
  // visibleFeatures / sceneFeatures stay untouched for drawing/export/scope completeness.
  assert.match(ATLAS_SCRIPT, /const visibleFeatures = computed\(\(\) => drillResolution\.value\.features\)/)
  assert.match(ATLAS_SCRIPT, /const sceneFeatures = computed\(\(\) => \{[\s\S]*?if \(showCatalogueReference\.value \|\| !hidden\.size\) return visibleFeatures\.value/)
  // selection/search/drill/deep-link guards
  assert.match(ATLAS_SCRIPT, /const selectableFeatures = computed\(\(\) => visibleFeatures\.value\.filter\(\(feature\) => isSelectableFeature\(feature\)\)\)/)
  assert.match(ATLAS_SCRIPT, /const selected = computed\(\(\) => \{[\s\S]*?return isSelectableFeature\(match\) \? match : null/)
  assert.match(ATLAS_SCRIPT, /function selectFeature\(id, \{ focus = false \} = \{\}\) \{[\s\S]*?if \(!isSelectableFeature\(feature\)\) return/)
  assert.match(ATLAS_SCRIPT, /function onMapDrill\(id\) \{[\s\S]*?if \(!isSelectableFeature\(feature\)\) return/)
  assert.match(ATLAS_SCRIPT, /function resolvePendingSelection\(\) \{[\s\S]*?if \(match && !isSelectableFeature\(match\)\) \{[\s\S]*?featureId\.value = ''/)
  assert.match(ATLAS_SCRIPT, /if \(select && String\(select\) === safeTargetId\) \{[\s\S]*?if \(merged && isSelectableFeature\(merged\)\) \{[\s\S]*?\} else if \(merged\) \{/)
  assert.match(ATLAS_SCRIPT, /for \(const item of visibleFeatures\.value\) \{\s*if \(!isSelectableFeature\(item\)\) continue/)
  assert.match(ATLAS_SCRIPT, /for \(const item of \[\.\.\.searchRemoteResults\.value, \.\.\.local\]\) \{[\s\S]*?if \(!isSelectableFeature\(item\)\) continue/)
  assert.match(ATLAS_SCRIPT, /function selectSearchResult\(item\) \{\s*if \(!item \|\| !isSelectableFeature\(item\)\) return/)

  // Top count reflects selectable real members, not carriers; map still renders all visible features.
  assert.match(ATLAS_TEMPLATE, /\{\{ selectableFeatures\.length \}\} 个单元/)
  assert.doesNotMatch(ATLAS_TEMPLATE, /visibleFeatures\.length \}\} 个单元/)

  assert.match(COMPARE_SCRIPT, /import \{ isDisplayOnlyPrefecture \} from '\.\.\/atlas\/displayCarriers\.js'/)
  assert.match(COMPARE_SCRIPT, /function isDisplayOnlyCarrierFeature\(feature\) \{[\s\S]*?return isDisplayOnlyPrefecture\(feature\)/)
  assert.doesNotMatch(COMPARE_SCRIPT, /typeof isDisplayOnlyPrefecture/, 'must not silently bypass the shared classifier')
  assert.match(COMPARE_SCRIPT, /function selectFeature\(feature, side\) \{\s*if \(!isSelectableFeature\(feature\)\) return/)
  assert.match(COMPARE_SCRIPT, /const counterpart = computed\(\(\) => \{[\s\S]*?if \(!current \|\| !isSelectableFeature\(current\.feature\)\) return null[\s\S]*?isSelectableFeature\(f\) && String\(f\.properties\?\.code \|\| ''\) === code/)
  assert.match(COMPARE_SCRIPT, /const selectableShapes = computed\(\(\) => shapes\.value\.map\(\(side\) => side\.filter\(\(shape\) => isSelectableFeature\(shape\.feature\)\)\)\)/)
  assert.match(COMPARE_SCRIPT, /const displayOnlyShapes = computed\(\(\) => shapes\.value\.map\(\(side\) => side\.filter\(\(shape\) => !isSelectableFeature\(shape\.feature\)\)\)\)/)
  // Carrier paths are decorative (no role/tabindex/key handler/click); interactive paths keep a11y contract.
  assert.match(COMPARE_TEMPLATE, /<path v-for="shape in displayOnlyShapes\[index\]"[\s\S]*?aria-hidden="true"><\/path>/)
  assert.match(COMPARE_TEMPLATE, /<path v-for="shape in selectableShapes\[index\]"[\s\S]*?:d="shape\.path"[\s\S]*?role="button" tabindex="0"[\s\S]*?@keydown="onShapeKeydown\(\$event, shape\.feature, index\)" @click\.stop="selectFeature\(shape\.feature, index\)"/)
  assert.match(COMPARE, /\.map-layer path\.map-shape--display-only\{cursor:default;pointer-events:none\}/)
})

// ---------------------------------------------------------------------------
// Atlas behavior
// ---------------------------------------------------------------------------
test('Atlas: carriers stay drawn but are excluded from options, deep links, selection, detail/edit and drill', async () => {
  const carrier = atlasFeature({ id: CARRIER_1980, code: '340100', name: '仅填色载体', kind: '' })
  const real = atlasFeature({ id: REAL_ID, code: '340100', name: '安庆地区', kind: '地区' })
  const sameCodeOtherYear = atlasFeature({ id: CARRIER_1997, year: 1980, code: '340100', name: '跨年普通地级', kind: '地区' })
  const catalogue = atlasFeature({ id: CATALOGUE_ID, code: '340200', name: '仅名录地级', kind: '' })
  const deepLink = `/atlas/?year=1980&level=prefecture&province=${PROVINCE}&featureId=${CARRIER_1980}`
  const app = createAtlas(deepLink, {
    features: [carrier, real, sameCodeOtherYear, catalogue],
    catalogueOnlyIds: [CATALOGUE_ID]
  })
  await app.settle()

  // 1) Drawing/scope: carrier remains in visibleFeatures, scene input and map items.
  assert.equal(app.state.visibleFeatures.value.length, 4)
  assert.ok(app.state.visibleFeatures.value.some((item) => item.featureId === CARRIER_1980))
  assert.ok(app.state.items.value.some((item) => item.id === CARRIER_1980), 'carrier map item must remain drawn')
  assert.ok(app.sceneInputs.some((ids) => ids.includes(CARRIER_1980)), 'carrier must still reach buildScene/map items')
  // 2) Only selectable real members are counted (catalogue-only behavior unchanged).
  assert.equal(app.state.selectableFeatures.value.length, 3)
  assert.equal(app.state.selectableFeatures.value.some((item) => item.featureId === CARRIER_1980), false)
  assert.ok(app.state.selectableFeatures.value.some((item) => item.featureId === CATALOGUE_ID))

  // 3) Deep link / address bar carrier featureId is cleared, not selected or editable.
  assert.equal(app.state.featureId.value, '')
  assert.equal(app.state.pendingFeatureId, '')
  assert.equal(app.state.selected.value, null)
  assert.equal(app.state.detailVisible.value, false)
  assert.equal(app.state.editHref.value, '')
  assert.equal(new URLSearchParams(app.urlSearch()).has('featureId'), false)

  // 4) Direct selection / double-click drill guards ignore the carrier; real feature still selects.
  app.api.actions.selectFeature(CARRIER_1980)
  assert.equal(app.state.featureId.value, '')
  assert.equal(app.state.selected.value, null)
  app.api.actions.selectFeature(REAL_ID)
  assert.equal(app.state.featureId.value, REAL_ID)
  assert.equal(app.state.selected.value.featureId, REAL_ID)
  assert.match(app.state.editHref.value, /^\/edit\/\?/)
  assert.ok(app.state.editHref.value.includes(`featureId=${REAL_ID}`))
  app.api.actions.selectFeature(CARRIER_1980)
  assert.equal(app.state.featureId.value, REAL_ID, 'carrier selection must not replace a real selection')
  app.api.actions.onMapDrill(CARRIER_1980)
  assert.equal(app.state.drillParent.value, null, 'carrier double-click must not start drill')
  assert.equal(app.state.drillStack.value.length, 0)

  // 5) Address-bar popstate with carrier featureId does not select it.
  app.api.actions.clearSelection()
  app.setUrlSearch(`?year=1980&level=prefecture&province=${PROVINCE}&featureId=${CARRIER_1980}`)
  app.api.actions.onPopState()
  assert.equal(app.state.featureId.value, '')
  assert.equal(app.state.selected.value, null)
  assert.equal(app.state.detailVisible.value, false)
  assert.equal(app.state.editHref.value, '')
  assert.equal(new URLSearchParams(app.urlSearch()).has('featureId'), false)
  // catalogue-only regression: still selectable, edit link stays gated by existing business rule.
  app.api.actions.selectFeature(CATALOGUE_ID)
  assert.equal(app.state.featureId.value, CATALOGUE_ID)
  assert.equal(app.state.selected.value.featureId, CATALOGUE_ID)
  assert.equal(app.state.editHref.value, '')

  // 6) Search options exclude carrier (local same code keeps ordinary divisions; remote too).
  app.state.searchQuery.value = '340100'
  await nextTick()
  let results = app.state.searchResults.value
  assert.ok(results.length >= 2)
  assert.equal(results.some((item) => item.featureId === CARRIER_1980), false, 'local search must not offer carrier')
  assert.ok(results.some((item) => item.featureId === REAL_ID))
  assert.ok(results.some((item) => item.featureId === CARRIER_1997), 'wrong-year registered id is an ordinary division here')
  app.state.searchRemoteResults.value = [
    { featureId: CARRIER_1980, code: '340100', name: '远程载体', level: 'prefecture', provinceCode: PROVINCE, year: 1980, kind: '' },
    { featureId: 'remote-real', code: '340100', name: '远程真实', level: 'prefecture', provinceCode: PROVINCE, year: 1980, kind: '地区' }
  ]
  app.state.searchRemoteQuery.value = '340100'
  app.state.searchRemoteYear.value = 1980
  await nextTick()
  results = app.state.searchResults.value
  assert.equal(results.some((item) => item.featureId === CARRIER_1980), false, 'remote search must not offer carrier')
  assert.ok(results.some((item) => item.featureId === 'remote-real'))
  // Search-result click guard ignores carrier even if called programmatically.
  app.api.actions.clearSelection()
  app.api.actions.selectSearchResult({ featureId: CARRIER_1980, code: '340100', name: '仅填色载体', level: 'prefecture', provinceCode: PROVINCE, year: 1980, kind: '' })
  assert.equal(app.state.featureId.value, '')
  assert.equal(app.state.selected.value, null)
})

test('Atlas: missing/conflicting fields fail closed, cross-year and ordinary same-code stay selectable', async () => {
  // Registered id but properties misses year (top-level year is only fallback metadata):
  // shared classifier fails closed, so it is not silently treated as a carrier.
  const missingYear = atlasFeature({
    id: CARRIER_1980_B,
    year: 1980,
    code: '340300',
    name: '缺年字段',
    kind: '',
    props: { featureId: CARRIER_1980_B, code: '340300', name: '缺年字段', level: 'prefecture', provinceCode: PROVINCE, kind: '' }
  })
  // Registered 1980 id but conflicting properties.level=county -> never matches.
  const wrongLevel = atlasFeature({
    id: CARRIER_1980_C,
    year: 1980,
    level: 'prefecture',
    code: '340400',
    name: '错层要素',
    kind: '县',
    props: { featureId: CARRIER_1980_C, code: '340400', name: '错层要素', level: 'county', provinceCode: PROVINCE, year: 1980, kind: '县' }
  })
  const ordinarySameCode = atlasFeature({ id: 'b'.repeat(64), year: 1980, code: '340100', name: '同码普通地级', kind: '地级市' })
  const carrier = atlasFeature({ id: CARRIER_1980, code: '340500', name: '仅填色载体', kind: '' })
  const app = createAtlas(`/atlas/?year=1980&level=prefecture&province=${PROVINCE}`, {
    features: [missingYear, wrongLevel, ordinarySameCode, carrier]
  })
  await app.settle()

  const carrierIds = app.state.selectableFeatures.value.map((item) => item.featureId)
  assert.equal(carrierIds.includes(CARRIER_1980), false, 'exact registered carrier excluded')
  assert.ok(carrierIds.includes(CARRIER_1980_B), 'missing/conflicting fields fail closed (not excluded)')
  assert.ok(carrierIds.includes('b'.repeat(64)), 'same-code ordinary prefecture stays selectable')
  assert.equal(app.state.selectableFeatures.value.length, 3)
  app.api.actions.selectFeature(CARRIER_1980_B)
  assert.equal(app.state.featureId.value, CARRIER_1980_B)
  assert.equal(app.state.selected.value.featureId, CARRIER_1980_B)
  // drawer/edit links remain available for ordinary/missing-field feature (not a carrier match)
  assert.match(app.state.editHref.value, /^\/edit\/\?/)
})

// ---------------------------------------------------------------------------
// Compare behavior
// ---------------------------------------------------------------------------
test('Compare: 1980 same-code carrier stays drawn but is not selectable or matched', () => {
  const cmp = makeCompareHarness()
  const carrier = compareFeature({ id: CARRIER_1980, code: '340100', name: '仅填色载体', kind: '' })
  const real1980 = compareFeature({ id: REAL_ID, code: '340100', name: '安庆地区', kind: '地区' })
  const realOtherSide = compareFeature({ id: 'b'.repeat(64), year: 1980, code: '340100', name: '对标真实', kind: '地区' })
  cmp.data.value = [[carrier, real1980], [carrier, realOtherSide]]
  cmp.selected.value = null

  // 1) Drawing preserved: all features stay in shapes; carrier splits into decorative shapes only.
  assert.equal(cmp.shapes.value[0].length, 2)
  assert.equal(cmp.shapes.value[1].length, 2)
  assert.deepEqual(cmp.selectableShapes.value[0].map((shape) => shape.feature.properties.featureId), [REAL_ID])
  assert.deepEqual(cmp.displayOnlyShapes.value[0].map((shape) => shape.feature.properties.featureId), [CARRIER_1980])
  assert.deepEqual(cmp.displayOnlyShapes.value[1].map((shape) => shape.feature.properties.featureId), [CARRIER_1980])

  // 2) Carrier cannot be selected (click/keyboard path reuses selectFeature guard) and never appears selected.
  cmp.selectFeature(carrier, 0)
  assert.equal(cmp.selected.value, null)
  assert.equal(cmp.isShapeSelected(carrier, 0), false)
  assert.deepEqual(cmp.apiCalls, [], 'carrier selection must not trigger focused native loading')

  // 3) Same-code counterpart matching ignores carriers in both directions.
  cmp.selected.value = { feature: real1980, side: 0 }
  assert.equal(cmp.counterpart.value?.properties?.featureId, 'b'.repeat(64),
    'opposite side must match the unique real same-code division, not the carrier')
  // Only carrier exists on the opposite side -> no counterpart match.
  cmp.data.value = [[real1980], [carrier]]
  cmp.selected.value = { feature: real1980, side: 0 }
  assert.equal(cmp.counterpart.value, null, 'carrier must never be reported as a same-code counterpart')
  // Direct selected carrier (defensive) also never matches.
  cmp.data.value = [[real1980], [realOtherSide]]
  cmp.selected.value = { feature: carrier, side: 0 }
  assert.equal(cmp.counterpart.value, null)
  assert.equal(cmp.isShapeSelected(carrier, 0), false)
})
