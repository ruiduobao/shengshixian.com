/*
 * Compare full-year download year gate regressions (synthetic fixtures only).
 *
 * Covers the public /api/files native-annual contract for Compare's
 * "下载全年数据" link:
 *   - available year: link appears only when the year is in the real rows/scope
 *   - unavailable year: no dead /api/download link; status explains scope
 *   - loading / error: no link is guessed; retry restores only real years
 *   - empty files list: no link and no invented year
 *   - complete 78-year listing: full-year capability is preserved
 *   - synthetic API: real handleNativeAnnual responses drive the component
 *
 * Run: node --test qa/test_compare_full_year_download.mjs
 * Optional compiler resolution for SFC compile checks:
 *   CTAMAP_VUE_COMPILER_SFC=file:///.../compiler-sfc.esm-browser.js
 */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { createHash } from 'node:crypto'
import { handleNativeAnnual } from '../cloud/native-annual.mjs'

const HERE = path.dirname(fileURLToPath(import.meta.url))
const COMPARE_FILE = new URL('../src/views/Compare.vue', import.meta.url)
const ROOT_VERSION = 'a'.repeat(64)

function waitFor(predicate, label = 'condition', timeoutMs = 1500) {
  return new Promise((resolve, reject) => {
    const deadline = Date.now() + timeoutMs
    const tick = () => {
      if (predicate()) return resolve()
      if (Date.now() > deadline) return reject(new Error(`timeout waiting for ${label}`))
      setTimeout(tick, 2)
    }
    tick()
  })
}

function listingResponse(payload, { precision = 'native', status = 200 } = {}) {
  const headers = new Headers()
  if (precision) headers.set('X-CTAmap-Precision', precision)
  return {
    ok: status >= 200 && status < 300,
    status,
    headers,
    async json() {
      if (typeof payload === 'function') return await payload()
      if (payload instanceof Error) throw payload
      return payload
    },
  }
}
function fileRow(year, bytes = 1000) {
  return {
    year,
    bytes,
    version: 'native-annual',
    url: `/api/download?year=${year}`,
    formats: { shp: { size: 100 }, kml: { size: 100 }, geojson: { size: 100 } },
  }
}
function nativePayload(years, { includeScope = true, complete = false } = {}) {
  const rows = years.map((year) => fileRow(year))
  const payload = { precision: 'native', files: rows }
  if (includeScope) {
    payload.scope = {
      kind: complete ? 'full' : 'verified-years',
      complete,
      availableYears: [...years],
      yearCount: years.length,
    }
  }
  return payload
}

function makeCompareApi() {
  const feature = (year) => ({
    type: 'Feature',
    properties: {
      featureId: `prov-${year}-110000`, code: '110000', name: `合成省-${year}`,
      level: 'province', provinceCode: '110000', provinceName: `合成省-${year}`,
      year, kind: '省',
    },
    geometry: { type: 'Polygon', coordinates: [[[115, 39], [117, 39], [117, 41], [115, 41], [115, 39]]] },
  })
  return {
    async prepareNativeFeatures() { return { rootVersion: ROOT_VERSION } },
    async fetchCatalog(year) {
      const entry = { code: '110000', name: '甲省', count: 1, bbox: [114, 38, 118, 42] }
      return {
        year: Number(year), sourceYear: Number(year), inherited: false,
        levels: { province: [entry], prefecture: [], county: [] },
      }
    },
    async fetchReviews() { return [] },
    async fetchNativeFeatures(request) {
      return {
        year: Number(request.year), level: String(request.level), province: String(request.province),
        features: [feature(request.year)], precision: 'native', warnings: [],
        catalogueOnlyIds: [], reviewedOverlay: null, historicalReference: false,
        precisionNote: '', rejected: false, rootVersion: ROOT_VERSION, scope: 'native-test',
        fullCoverage: true, partial: false, coverage: null, overlay: null,
      }
    },
  }
}

function createCompare({
  search = '?year=1999&to=1999&province=110000&level=province',
  options = [1999],
  fetchHook = null,
  api = makeCompareApi(),
} = {}) {
  const source = fs.readFileSync(COMPARE_FILE, 'utf8')
  const match = source.match(/<script setup>([\s\S]*?)<\/script>/)
  if (!match) throw new Error('Compare.vue missing script setup')
  const script = match[1].replace(/^import[\s\S]*?from\s+['"][^'"]+['"];?[ \t]*$/gm, '')
  const loc = { search, href: `http://localhost/compare/${search}` }
  const events = []
  const windowMock = {
    location: loc,
    history: {
      state: null,
      replaceState(state, _title, url) {
        this.state = state
        const next = new URL(String(url), 'http://localhost')
        loc.href = next.href
        loc.search = next.search
      },
    },
    addEventListener() {},
    removeEventListener() {},
    dispatchEvent(event) { events.push(event); return true },
  }
  const watchers = []
  const lifecycle = { mounted: [], unmounted: [] }
  const fetchCalls = []
  const mocks = {
    computed: (fn) => ({ get value() { return fn() } }),
    ref: (value) => ({ value }),
    shallowRef: (value) => ({ value }),
    watch: (sources, cb, opts) => { watchers.push({ sources, cb, opts }); return () => {} },
    onMounted: (fn) => lifecycle.mounted.push(fn),
    onBeforeUnmount: (fn) => lifecycle.unmounted.push(fn),
    atlasApi: api,
    project: (lon, lat) => (Array.isArray(lon) ? [Number(lon[0]), Number(lon[1])] : [Number(lon), Number(lat)]),
    maritimePaths: () => [],
    maritimeSegments: [],
    toRaw: (value) => value,
    window: windowMock,
    URLSearchParams,
    URL,
    AbortController,
    ResizeObserver: class { observe() {} disconnect() {} },
    setTimeout,
    clearTimeout,
    CustomEvent: class { constructor(type, init) { this.type = type; this.detail = init?.detail } },
    getRememberedYear: () => null,
    latestYear: (list) => list[list.length - 1],
    loadYearOptions: async () => ({ ok: true, options: [...options] }),
    mergeYearOptions: (list, preserved) => [...new Set([...(list || []), ...(preserved || [])].filter(Number.isInteger))].sort((a, b) => a - b),
    preservedYearOptions: (a, b) => [a, b].filter(Number.isInteger),
    rememberSuccessfulYear: () => {},
    validYearValue: (value) => {
      if (value === null || value === undefined || value === '') return null
      const n = Number(value)
      return Number.isInteger(n) && n >= 1949 && n <= 2026 ? n : null
    },
    yearAvailabilityErrorText: (_error, fallback) => fallback || '年份列表暂不可用',
    fetch: async (url, init = {}) => {
      fetchCalls.push({ url: String(url), method: init.method || 'GET', signal: init.signal, init })
      if (typeof fetchHook === 'function') return await fetchHook(url, init)
      throw new Error(`unexpected fetch ${url}`)
    },
  }
  const factory = new Function(...Object.keys(mocks), `${script}\nreturn {
    year, to, province, level, yearLookup, data, sides, errors, catalog, loading,
    selected, selectedYear, selectedProps, selectedFeatureId,
    precisionInfo, shapes, initYearAvailability, handleScopeChange,
    downloadState, downloadYears, downloadError, loadDownloadAvailability,
    fullYearTargetYear, fullYearDownloadAvailable, fullYearDownloadUrl, fullYearDownloadStatusText,
    showMaritime, partialCoverageNote
  };`)
  const component = factory(...Object.values(mocks))
  return {
    ...component,
    source,
    fetchCalls,
    mount() { for (const fn of lifecycle.mounted) fn() },
    unmount() { for (const fn of lifecycle.unmounted) fn() },
    setYear(value, key = 'year') { component[key].value = value },
    select(side, featureYear = 1999) {
      component.selected.value = {
        side,
        feature: {
          type: 'Feature',
          properties: { featureId: `prov-${featureYear}-110000`, code: '110000', name: `合成省-${featureYear}` },
          geometry: null,
        },
      }
    },
    clearSelection() { component.selected.value = null },
  }
}

function deferred() {
  let resolve
  let reject
  const promise = new Promise((res, rej) => { resolve = res; reject = rej })
  return { promise, resolve, reject }
}

test('Compare gate: 1999-only listing allows 1999 and blocks 1960/2026 in empty and selected states', async () => {
  const cmp = createCompare({
    fetchHook: async () => listingResponse(nativePayload([1999])),
  })
  await cmp.loadDownloadAvailability()
  assert.equal(cmp.downloadState.value, 'ready')
  assert.deepEqual(cmp.downloadYears.value, [1999])
  assert.equal(cmp.downloadError.value, '')

  // Empty detail state (no selection) targets left year; a null year has no link.
  assert.equal(cmp.selected.value, null)
  cmp.setYear(null)
  assert.equal(cmp.fullYearTargetYear.value, null)
  assert.equal(cmp.fullYearDownloadAvailable.value, false)
  assert.equal(cmp.fullYearDownloadUrl.value, '')
  assert.equal(cmp.fullYearDownloadStatusText.value, '当前可下载全年数据：1999；请先选择年份。')
  cmp.setYear(1999)
  assert.equal(cmp.fullYearTargetYear.value, 1999)
  assert.equal(cmp.fullYearDownloadAvailable.value, true)
  assert.equal(cmp.fullYearDownloadUrl.value, '/api/download?year=1999')
  assert.equal(cmp.fullYearDownloadStatusText.value, '')

  cmp.setYear(2026)
  assert.equal(cmp.fullYearTargetYear.value, 2026)
  assert.equal(cmp.fullYearDownloadAvailable.value, false)
  assert.equal(cmp.fullYearDownloadUrl.value, '')
  assert.match(cmp.fullYearDownloadStatusText.value, /当前可下载全年数据：1999/)
  assert.match(cmp.fullYearDownloadStatusText.value, /2026 年暂未开放下载/)

  cmp.setYear(1960)
  assert.equal(cmp.fullYearDownloadAvailable.value, false)
  assert.equal(cmp.fullYearDownloadUrl.value, '')
  assert.match(cmp.fullYearDownloadStatusText.value, /1960 年暂未开放下载/)

  // Selected detail: selected side year is the target, not always the left year.
  cmp.setYear(1999)
  cmp.setYear(2026, 'to')
  cmp.select(1, 2026)
  assert.equal(cmp.selectedYear.value, 2026)
  assert.equal(cmp.fullYearTargetYear.value, 2026)
  assert.equal(cmp.fullYearDownloadAvailable.value, false)
  assert.equal(cmp.fullYearDownloadUrl.value, '')

  cmp.select(1, 1999)
  cmp.setYear(2026, 'to') // no feature year dependency; selectedYear still follows side boundary year
  assert.equal(cmp.selectedYear.value, 2026)
  assert.equal(cmp.fullYearDownloadUrl.value, '')

  cmp.setYear(1999, 'to')
  assert.equal(cmp.fullYearTargetYear.value, 1999)
  assert.equal(cmp.fullYearDownloadAvailable.value, true)
  assert.equal(cmp.fullYearDownloadUrl.value, '/api/download?year=1999')

  cmp.select(0, 1999)
  assert.equal(cmp.selectedYear.value, 1999)
  assert.equal(cmp.fullYearDownloadUrl.value, '/api/download?year=1999')

  // A year passed in the URL but absent from /api/files must not produce a dead link.
  cmp.clearSelection()
  cmp.setYear(1999)
  cmp.setYear(1960, 'to')
  assert.equal(cmp.fullYearTargetYear.value, 1999)
  assert.equal(cmp.fullYearDownloadUrl.value, '/api/download?year=1999')
  cmp.setYear(1960)
  assert.equal(cmp.fullYearTargetYear.value, 1960)
  assert.equal(cmp.fullYearDownloadUrl.value, '')
  assert.match(cmp.fullYearDownloadStatusText.value, /1960 年暂未开放下载/)
  assert.equal(cmp.fetchCalls.filter((call) => call.url === '/api/files').length, 1)
})

test('Compare gate: complete 78-year and real partial multi-year listings preserve available-year ability', async () => {
  const allYears = Array.from({ length: 78 }, (_, index) => 1949 + index)
  const full = createCompare({
    search: '?year=2018&to=2019&province=110000&level=province',
    options: allYears,
    fetchHook: async () => listingResponse({
      precision: 'native',
      files: allYears.map((year) => fileRow(year)),
      // Native complete index omits scope; rows remain authoritative.
    }),
  })
  await full.loadDownloadAvailability()
  assert.equal(full.downloadState.value, 'ready')
  assert.equal(full.downloadYears.value.length, 78)
  assert.equal(full.downloadYears.value[0], 1949)
  assert.equal(full.downloadYears.value[77], 2026)
  for (const year of [1949, 1960, 1999, 2018, 2019, 2026]) {
    full.setYear(year)
    assert.equal(full.fullYearDownloadAvailable.value, true, `${year} should be downloadable in complete listing`)
    assert.equal(full.fullYearDownloadUrl.value, `/api/download?year=${year}`)
    assert.equal(full.fullYearDownloadStatusText.value, '')
  }
  assert.equal(/\bFULL_YEAR_OPTIONS\b|Array\.from\(\s*\{\s*length:\s*78/.test(full.source), false,
    'Compare must not hardcode a 78-year fallback')

  // Map year options (78 years) must not leak into download availability:
  // only the /api/files rows/scope decide the full-year link.
  const mapYearsOnly = createCompare({
    search: '?year=2018&to=2019&province=110000&level=province',
    options: allYears,
    fetchHook: async () => listingResponse(nativePayload([1999])),
  })
  await mapYearsOnly.loadDownloadAvailability()
  assert.deepEqual(mapYearsOnly.downloadYears.value, [1999])
  mapYearsOnly.setYear(2026)
  assert.equal(mapYearsOnly.fullYearDownloadAvailable.value, false)
  assert.equal(mapYearsOnly.fullYearDownloadUrl.value, '')
  assert.match(mapYearsOnly.fullYearDownloadStatusText.value, /2026 年暂未开放下载/)

  const partial = createCompare({
    search: '?year=1960&to=1999&province=110000&level=province',
    options: [1999, 1960],
    fetchHook: async () => listingResponse(nativePayload([1960, 1999])),
  })
  await partial.loadDownloadAvailability()
  assert.deepEqual(partial.downloadYears.value, [1960, 1999])
  partial.setYear(1960)
  assert.equal(partial.fullYearDownloadAvailable.value, true)
  assert.equal(partial.fullYearDownloadUrl.value, '/api/download?year=1960')
  partial.setYear(1999)
  assert.equal(partial.fullYearDownloadAvailable.value, true)
  assert.equal(partial.fullYearDownloadUrl.value, '/api/download?year=1999')
  partial.setYear(2000)
  assert.equal(partial.fullYearDownloadAvailable.value, false)
  assert.equal(partial.fullYearDownloadUrl.value, '')
  assert.match(partial.fullYearDownloadStatusText.value, /当前可下载全年数据：1960、1999/)
  assert.match(partial.fullYearDownloadStatusText.value, /2000 年暂未开放下载/)
})

test('Compare gate: loading state never guesses a link and late responses stay out of scope', async () => {
  const gate = deferred()
  const cmp = createCompare({
    fetchHook: async () => gate.promise,
  })
  const pending = cmp.loadDownloadAvailability()
  assert.equal(cmp.downloadState.value, 'loading')
  assert.equal(cmp.fullYearDownloadAvailable.value, false)
  assert.equal(cmp.fullYearDownloadUrl.value, '')
  assert.match(cmp.fullYearDownloadStatusText.value, /正在读取可下载年份/)

  gate.resolve(listingResponse(nativePayload([1999])))
  await pending
  assert.equal(cmp.downloadState.value, 'ready')
  assert.equal(cmp.fullYearDownloadUrl.value, '/api/download?year=1999')

  // A later request supersedes an older pending one.
  const first = deferred()
  const second = deferred()
  let call = 0
  const racing = createCompare({
    fetchHook: async () => (++call === 1 ? first.promise : second.promise),
  })
  const firstPending = racing.loadDownloadAvailability()
  const secondPending = racing.loadDownloadAvailability()
  second.resolve(listingResponse(nativePayload([2026])))
  await secondPending
  assert.equal(racing.downloadState.value, 'ready')
  assert.deepEqual(racing.downloadYears.value, [2026])
  first.resolve(listingResponse(nativePayload([1999])))
  await firstPending
  assert.equal(racing.downloadState.value, 'ready')
  assert.deepEqual(racing.downloadYears.value, [2026], 'stale response must not overwrite newer availability')

  const aborted = deferred()
  const closing = createCompare({
    fetchHook: (_url, init) => new Promise((resolve, reject) => {
      aborted.promise.then(resolve, reject)
      init.signal?.addEventListener('abort', () => {
        reject(Object.assign(new Error('aborted'), { name: 'AbortError', aborted: true }))
      }, { once: true })
    }),
  })
  const closingPending = closing.loadDownloadAvailability()
  closing.unmount()
  aborted.resolve(listingResponse(nativePayload([1999])))
  await closingPending
  assert.equal(closing.downloadState.value, 'loading', 'unmount abort must not commit or report a user-visible error')
  assert.equal(closing.downloadError.value, '')
  assert.equal(closing.fullYearDownloadUrl.value, '')
})

test('Compare gate: loading failure modes fail closed and retry recovers real years', async () => {
  const failures = [
    ['HTTP 503', async () => listingResponse({ error: '下载服务暂不可用' }, { status: 503 })],
    ['network error', async () => { throw new Error('network down') }],
    ['malformed payload', async () => listingResponse({ files: 'not-an-array' })],
    ['malformed scope', async () => listingResponse({ precision: 'native', files: [fileRow(1999)], scope: { availableYears: '1999' } })],
    ['missing native precision', async () => listingResponse({ precision: 'overview', files: [fileRow(1999)] }, { precision: '' })],
    ['non-native precision', async () => listingResponse({ precision: 'simplified', files: [fileRow(1999)] }, { precision: '' })],
    ['header-only non-native precision', async () => listingResponse({ precision: 'simplified', files: [fileRow(1999)] }, { precision: 'simplified' })],
  ]
  for (const [label, fetchHook] of failures) {
    const cmp = createCompare({ fetchHook })
    await cmp.loadDownloadAvailability()
    assert.equal(cmp.downloadState.value, 'error', label)
    assert.deepEqual(cmp.downloadYears.value, [], label)
    assert.equal(cmp.fullYearDownloadAvailable.value, false, label)
    assert.equal(cmp.fullYearDownloadUrl.value, '', label)
    assert.match(cmp.fullYearDownloadStatusText.value, /暂不可用/, label)
    assert.match(cmp.fullYearDownloadStatusText.value, /重试/, label)
    assert.equal(cmp.downloadError.value, '下载范围暂不可用，请稍后重试', label)
  }

  let mode = 'fail'
  const retry = createCompare({
    fetchHook: async () => {
      if (mode === 'fail') return listingResponse({}, { status: 503 })
      return listingResponse(nativePayload([1999]))
    },
  })
  await retry.loadDownloadAvailability()
  assert.equal(retry.downloadState.value, 'error')
  assert.equal(retry.fullYearDownloadUrl.value, '')
  mode = 'ok'
  await retry.loadDownloadAvailability()
  assert.equal(retry.downloadState.value, 'ready')
  assert.deepEqual(retry.downloadYears.value, [1999])
  assert.equal(retry.fullYearDownloadUrl.value, '/api/download?year=1999')
  assert.equal(retry.fullYearDownloadStatusText.value, '')
  assert.equal(retry.fetchCalls.filter((call) => call.url === '/api/files').length, 2)
})

test('Compare gate: empty files list returns no link for empty, malformed rows, or empty scope intersection', async () => {
  const cases = [
    ['empty files with empty scope', { precision: 'native', files: [], scope: { kind: 'verified-years', complete: false, availableYears: [], yearCount: 0 } }],
    ['empty files without scope', { precision: 'native', files: [] }],
    ['empty files with scope year', { precision: 'native', files: [], scope: { availableYears: [1999] } }],
    ['rows present but metadata invalid', { precision: 'native', files: [{ year: 1999, bytes: 0, url: '/api/download?year=1999' }], scope: { availableYears: [1999] } }],
    ['row url points to wrong year', { precision: 'native', files: [{ year: 1999, bytes: 100, url: '/api/download?year=2026' }], scope: { availableYears: [1999] } }],
  ]
  for (const [label, payload] of cases) {
    const cmp = createCompare({ fetchHook: async () => listingResponse(payload) })
    await cmp.loadDownloadAvailability()
    assert.equal(cmp.downloadState.value, 'ready', label)
    assert.equal(cmp.fullYearDownloadAvailable.value, false, label)
    assert.equal(cmp.fullYearDownloadUrl.value, '', label)
    assert.match(cmp.fullYearDownloadStatusText.value, /当前暂无可下载的全年数据/, label)
  }
})

test('Compare template and SFC compile: link is gated with v-if, fallback note has retry, no unconditional dead link', async () => {
  const source = fs.readFileSync(COMPARE_FILE, 'utf8')
  assert.doesNotMatch(source, /<a v-else :href="fullYearDownloadUrl">/)
  const links = source.match(/<a v-(?:else-)?if="fullYearDownloadAvailable"[^>]*:href="fullYearDownloadUrl"/g) || []
  assert.equal(links.length, 2, 'both selected-without-featureId and empty-detail links must be gated')
  const notes = source.match(/<span v-else class="full-year-download-note"[^>]*>\{\{ fullYearDownloadStatusText \}\}/g) || []
  assert.equal(notes.length, 2, 'both gated locations need an unavailable-year status note')
  assert.equal((source.match(/v-if="downloadState === 'error'" type="button" class="download-retry" @click="loadDownloadAvailability"/g) || []).length, 2)
  assert.match(source, /const fullYearDownloadAvailable = computed\(\(\) => \{/)
  assert.match(source, /const fullYearDownloadUrl = computed\(\(\) => \{[\s\S]*?if \(!fullYearDownloadAvailable\.value\) return ''/)
  assert.match(source, /const fullYearDownloadStatusText = computed\(\(\) => \{/)
  assert.match(source, /fetch\('\/api\/files'/)
  assert.match(source, /cache: 'no-store'/)
  assert.match(source, /loadDownloadAvailability\(\)\n\}\)/)
  assert.match(source, /downloadController\?\.abort\(\)/)

  let compiler = null
  const candidates = [
    process.env.CTAMAP_VUE_COMPILER_SFC,
    '@vue/compiler-sfc',
    pathToFileURL(path.resolve(HERE, '../../../../../git-work/web-next/node_modules/@vue/compiler-sfc/dist/compiler-sfc.esm-browser.js')).href,
    pathToFileURL(path.resolve(HERE, '../../../git-work/web-next/node_modules/@vue/compiler-sfc/dist/compiler-sfc.esm-browser.js')).href,
    pathToFileURL(path.resolve('<local-ctamap>/git-work/web-next/node_modules/@vue/compiler-sfc/dist/compiler-sfc.cjs.js')).href,
    pathToFileURL(path.resolve('<local-ctamap>/git-work/web-next/node_modules/@vue/compiler-sfc/dist/compiler-sfc.esm-browser.js')).href,
  ].filter(Boolean)
  for (const candidate of candidates) {
    try {
      compiler = await import(candidate)
      break
    } catch { /* try next resolution */ }
  }
  assert.ok(compiler, 'Vue SFC compiler unavailable; set CTAMAP_VUE_COMPILER_SFC or run with npm dependencies present')
  const { descriptor, errors } = compiler.parse(source, { filename: 'Compare.vue' })
  assert.equal(errors.length, 0)
  assert.ok(descriptor.scriptSetup)
  assert.ok(descriptor.template)
  const script = compiler.compileScript(descriptor, { id: 'compare-download-test' })
  const template = compiler.compileTemplate({
    source: descriptor.template.content,
    filename: 'Compare.vue',
    id: 'compare-download-test',
    compilerOptions: { bindingMetadata: script.bindings },
  })
  assert.equal(template.errors.length, 0, template.errors.map(String).join('\n'))
})

// ---------------------------------------------------------------------------
// Synthetic native-annual API fixtures (real handler, in-memory R2)
// ---------------------------------------------------------------------------

const encoder = new TextEncoder()
const sha256 = (bytes) => createHash('sha256').update(bytes).digest('hex')
const bytesOf = (value) => (value instanceof Uint8Array ? value : encoder.encode(typeof value === 'string' ? value : JSON.stringify(value)))
const PREFIX = 'native-annual/'
const FIELDS = ['featureId', 'code', 'name', 'level', 'provinceCode', 'provinceName', 'year', 'kind']
const FORMATS = ['shp', 'kml', 'geojson']

class MockR2 {
  constructor(entries = new Map()) {
    this.entries = new Map()
    for (const [key, value] of entries) this.entries.set(key, bytesOf(value))
  }
  async get(key, options) {
    const entry = this.entries.get(key)
    if (entry === undefined) return null
    const requested = options && options.range ? options.range : null
    const offset = requested ? requested.offset : 0
    const length = requested ? requested.length : entry.byteLength
    const bytes = entry.subarray(offset, offset + length)
    return {
      size: entry.byteLength,
      range: requested ? { offset, length } : undefined,
      body: new ReadableStream({
        start(controller) { controller.enqueue(bytes); controller.close() },
      }),
      arrayBuffer: async () => entry.buffer.slice(entry.byteOffset, entry.byteOffset + entry.byteLength),
    }
  }
  async head(key) {
    const entry = this.entries.get(key)
    if (entry === undefined) return null
    return { size: entry.byteLength, body: null, arrayBuffer: async () => entry.buffer.slice(entry.byteOffset, entry.byteOffset + entry.byteLength) }
  }
}

function putObject(objects, relativeKey, text) {
  const bytes = bytesOf(text)
  objects.set(`${PREFIX}${relativeKey}`, bytes)
  return { key: relativeKey, bytes: bytes.byteLength, sha256: sha256(bytes) }
}

function apiFixture(years) {
  const objects = new Map()
  const entries = years.map((year) => {
    const gpkg = putObject(objects, `downloads/T${year}.gpkg`, `GPKG-${year}`)
    const formats = {}
    for (const format of FORMATS) {
      formats[format] = putObject(objects, `annual-formats/${year}/${format}.zip`, `${format}-${year}`)
    }
    return { year, gpkg, formats }
  })
  const doc = { schemaVersion: 1, version: 'native-annual', precision: 'native', fields: [...FIELDS], years: entries }
  objects.set(`${PREFIX}index.json`, bytesOf(JSON.stringify(doc)))
  return { env: { DATA: new MockR2(objects) }, objects, doc }
}

function handlerFetch(env) {
  return async (url, init = {}) => {
    const request = new Request(`https://example.test${url}`, {
      method: init.method || 'GET',
      headers: init.headers || {},
    })
    return await handleNativeAnnual(request, env)
  }
}

test('Synthetic API: 1999-only native index drives Compare gate and real download route', async () => {
  const { env } = apiFixture([1999])
  const listing = await handleNativeAnnual(new Request('https://example.test/api/files'), env)
  assert.equal(listing.status, 200)
  assert.equal(listing.headers.get('x-ctamap-precision'), 'native')
  const listingData = await listing.json()
  assert.deepEqual(listingData.files.map((file) => file.year), [1999])
  assert.deepEqual(listingData.scope.availableYears, [1999])
  assert.equal(listingData.scope.complete, false)

  const allowed = await handleNativeAnnual(new Request('https://example.test/api/download?year=1999'), env)
  assert.equal(allowed.status, 200)
  assert.equal(allowed.headers.get('x-ctamap-year'), '1999')
  assert.equal(await allowed.text(), 'GPKG-1999')
  for (const year of [1960, 2000, 2026]) {
    const blocked = await handleNativeAnnual(new Request(`https://example.test/api/download?year=${year}`), env)
    assert.equal(blocked.status, 404, `year ${year}`)
    assert.equal(blocked.headers.get('x-ctamap-available-years'), '1999')
  }

  const cmp = createCompare({
    search: '?year=1960&to=2026&province=110000&level=province',
    options: [1999, 1960, 2026],
    fetchHook: handlerFetch(env),
  })
  cmp.mount()
  await waitFor(() => cmp.downloadState.value === 'ready', 'Compare synthetic API availability')
  assert.deepEqual(cmp.downloadYears.value, [1999])
  assert.equal(cmp.fullYearDownloadUrl.value, '', '1960/2026 must not get a link on a 1999-only API')
  assert.match(cmp.fullYearDownloadStatusText.value, /当前可下载全年数据：1999/)
  assert.match(cmp.fullYearDownloadStatusText.value, /1960 年暂未开放下载/)
  cmp.setYear(1999)
  assert.equal(cmp.fullYearDownloadUrl.value, '/api/download?year=1999')
  assert.equal(cmp.fullYearDownloadStatusText.value, '')

  // /api/files?year=1960 is an allowed empty row response with the real 1999 scope.
  const emptyYear = await handleNativeAnnual(new Request('https://example.test/api/files?year=1960'), env)
  assert.equal(emptyYear.status, 200)
  const emptyYearData = await emptyYear.json()
  assert.deepEqual(emptyYearData.files, [])
  assert.deepEqual(emptyYearData.scope.availableYears, [1999])
  cmp.unmount()
})

test('Synthetic API: partial multi-year and complete 78-year responses preserve allowed years', async () => {
  const partial = apiFixture([1960, 1999])
  const partialCmp = createCompare({
    search: '?year=1960&to=1999&province=110000&level=province',
    options: [1960, 1999],
    fetchHook: handlerFetch(partial.env),
  })
  await partialCmp.loadDownloadAvailability()
  assert.deepEqual(partialCmp.downloadYears.value, [1960, 1999])
  partialCmp.setYear(1960)
  assert.equal(partialCmp.fullYearDownloadUrl.value, '/api/download?year=1960')
  partialCmp.setYear(2000)
  assert.equal(partialCmp.fullYearDownloadUrl.value, '')
  assert.match(partialCmp.fullYearDownloadStatusText.value, /当前可下载全年数据：1960、1999/)
  assert.match(partialCmp.fullYearDownloadStatusText.value, /2000 年暂未开放下载/)

  const allYears = Array.from({ length: 78 }, (_, index) => 1949 + index)
  const complete = apiFixture(allYears)
  const completeCmp = createCompare({
    search: '?year=2018&to=2019&province=110000&level=province',
    options: allYears,
    fetchHook: handlerFetch(complete.env),
  })
  await completeCmp.loadDownloadAvailability()
  assert.equal(completeCmp.downloadYears.value.length, 78)
  for (const year of [1949, 1960, 1999, 2026]) {
    completeCmp.setYear(year)
    assert.equal(completeCmp.fullYearDownloadUrl.value, `/api/download?year=${year}`)
  }
  const missing = await handleNativeAnnual(new Request('https://example.test/api/download?year=2000'), apiFixture([1999]).env)
  assert.equal(missing.status, 404)
})

test('Synthetic API: corrupt index 503 and empty index 503 fail closed through the real handler', async () => {
  const corrupt = apiFixture([1999])
  corrupt.env.DATA.entries.set(`${PREFIX}index.json`, bytesOf('{not-json'))
  const corruptResponse = await handleNativeAnnual(new Request('https://example.test/api/files'), corrupt.env)
  assert.equal(corruptResponse.status, 503)
  const corruptCmp = createCompare({
    fetchHook: handlerFetch(corrupt.env),
  })
  await corruptCmp.loadDownloadAvailability()
  assert.equal(corruptCmp.downloadState.value, 'error')
  assert.equal(corruptCmp.fullYearDownloadAvailable.value, false)
  assert.equal(corruptCmp.fullYearDownloadUrl.value, '')
  assert.match(corruptCmp.fullYearDownloadStatusText.value, /暂不可用/)

  const empty = apiFixture([])
  const emptyResponse = await handleNativeAnnual(new Request('https://example.test/api/files'), empty.env)
  assert.equal(emptyResponse.status, 503)
  const emptyData = await emptyResponse.json()
  // F master keeps the plain 'incomplete' code; newer public-error contract maps
  // internal 'incomplete' to stable 'corrupt'. Both are 503 fail-closed.
  assert.ok(['corrupt', 'incomplete'].includes(emptyData.code), `unexpected empty-index code: ${emptyData.code}`)
  if (Object.hasOwn(emptyData, 'retryable')) assert.equal(emptyData.retryable, true)
  const emptyCmp = createCompare({
    fetchHook: handlerFetch(empty.env),
  })
  await emptyCmp.loadDownloadAvailability()
  assert.equal(emptyCmp.downloadState.value, 'error', 'empty index contract error must not guess a link')
  assert.equal(emptyCmp.fullYearDownloadAvailable.value, false)
  assert.equal(emptyCmp.fullYearDownloadUrl.value, '')
  assert.match(emptyCmp.fullYearDownloadStatusText.value, /暂不可用/)

  // A 2xx empty list (e.g. filtered row or future scoped API) also yields no link.
  const emptyListCmp = createCompare({
    fetchHook: async () => listingResponse({ precision: 'native', files: [], scope: { availableYears: [] } }),
  })
  await emptyListCmp.loadDownloadAvailability()
  assert.equal(emptyListCmp.downloadState.value, 'ready')
  assert.equal(emptyListCmp.fullYearDownloadAvailable.value, false)
  assert.equal(emptyListCmp.fullYearDownloadUrl.value, '')
  assert.match(emptyListCmp.fullYearDownloadStatusText.value, /当前暂无可下载的全年数据/)
})

test('Compare copy and maritime visibility stay precise for national vs province scope', () => {
  const provinceCmp = createCompare({
    search: '?year=2018&to=2019&province=370000&level=prefecture',
  })
  assert.equal(provinceCmp.province.value, '370000')
  assert.equal(provinceCmp.showMaritime.value, false, 'province scope must not draw the national maritime line')

  const nationalCmp = createCompare({
    search: '?year=2018&to=2019&province=all&level=prefecture',
  })
  assert.equal(nationalCmp.province.value, 'all')
  assert.equal(nationalCmp.showMaritime.value, true, 'real national scope still draws the maritime line')

  const note = provinceCmp.partialCoverageNote({
    scope: 'narrow-preview-only',
    previewOnly: true,
    coverage: { years: [2018, 2019], levels: ['prefecture'], provinces: ['370000'] },
  }, '370000')
  assert.match(note, /局部/)
  assert.match(note, /不宣称全国或完整/)
  assert.doesNotMatch(note, /[A-Za-z]/, 'partial-range note must not expose English internal scope tokens')
  assert.doesNotMatch(note, /请求=|预览/)

  const source = provinceCmp.source
  assert.match(source, /const showMaritime = computed\(\(\) => province\.value === 'all'\)/)
  assert.match(source, /<g v-if="showMaritime" class="maritime-layer"/)
  assert.doesNotMatch(source, /十段线为现代参考示意/)
  assert.doesNotMatch(source, /仅完整覆盖根/)
  assert.match(source, /局部范围原始精度/)

  const atlasSource = fs.readFileSync(new URL('../src/views/Atlas.vue', import.meta.url), 'utf8')
  assert.doesNotMatch(atlasSource, /十段线为现代参考示意/)
  assert.doesNotMatch(atlasSource, /<p class="maritime-note"/)
})
