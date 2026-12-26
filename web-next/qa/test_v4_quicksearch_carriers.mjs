/*
 * V4 QuickSearch display-only prefecture carrier filtering regression.
 *
 * 1) Static contract: 212-ID registry must never be statically imported/inlined;
 *    only a guarded dynamic import of src/atlas/displayCarriers.js after a
 *    successful search response that contains candidate-year prefecture rows.
 * 2) Exact semantics against the real displayCarriers module: only registered
 *    featureId + year + level=prefecture rows are dropped; same-name/same-code
 *    ordinary historical rows, other years, other levels stay.
 * 3) Behavioural checks over the real QuickSearch <script setup> with a tiny
 *    Vue reactivity shim: no fetch when idle, stale requests (including across
 *    the dynamic import await) never land, failures never backfill old results,
 *    empty-after-filter reports empty (not results), keyboard index stays valid.
 *
 * No browser, network, or build required. Temp modules live under os.tmpdir().
 * Run: node --test qa/test_v4_quicksearch_carriers.mjs
 */
import { test, after } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const QUICK_URL = new URL('../src/components/QuickSearch.vue', import.meta.url)
const CARRIERS_URL = new URL('../src/atlas/displayCarriers.js', import.meta.url)
const quick = fs.readFileSync(QUICK_URL, 'utf8')
const script = quick.match(/<script setup>([\s\S]*?)<\/script>/)?.[1] || ''
const template = quick.match(/<template>([\s\S]*)<\/template>/)?.[1] || ''
const carriers = await import(CARRIERS_URL)

const nativeSetTimeout = setTimeout
const wait = (ms) => new Promise((resolve) => nativeSetTimeout(resolve, ms))
const DEBOUNCE_WAIT = 330
const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'ctamap-qsearch-'))
let moduleSeq = 0

after(() => {
  try { fs.rmSync(tmpDir, { recursive: true, force: true }) } catch { /* best effort */ }
})

test('displayCarriers stays out of static imports and is lazy-loaded only on success', () => {
  assert.doesNotMatch(script, /(^|\n)\s*import\s+[^\n]*displayCarriers/)
  assert.doesNotMatch(script, /from\s+['"][^'"]*displayCarriers/)
  assert.ok(!/import\s*\{[^}]*isDisplayOnlyPrefecture[^}]*\}/.test(script))
  assert.match(script, /const \{ isDisplayOnlyPrefecture \} = await import\('\.\.\/atlas\/displayCarriers\.js'\)/)

  // 动态 import 必须位于成功响应分支内、候选年地级行守卫之后
  const importIndex = script.indexOf("await import('../atlas/displayCarriers.js')")
  const guardIndex = script.lastIndexOf('if (hasCandidateCarrierRow(rows))', importIndex)
  assert.ok(importIndex > 0 && guardIndex > 0 && guardIndex < importIndex, 'dynamic import must be guarded by carrier-row check')
  const successGate = script.lastIndexOf('if (!response.ok || !data', importIndex)
  assert.ok(successGate > 0 && successGate < guardIndex, 'dynamic import must only run after a successful response')

  // 过滤直接作用在原始 row 上，且只按模块精确匹配结果排除
  assert.match(script, /rows = rows\.filter\(row => !isDisplayOnlyPrefecture\(row\)\)/)
  assert.ok(script.indexOf('if (id !== requestId) return') < guardIndex, 'stale response check must precede carrier filtering')
  assert.match(script, /await import\('\.\.\/atlas\/displayCarriers\.js'\)[\s\S]{0,140}?if \(id !== requestId\) return/)

  // 禁止名称/后缀/代码文字规则，禁止内联 212 个 ID
  assert.doesNotMatch(script, /\.name\.(includes|startsWith|endsWith|match)|\.endsWith\(|\.startsWith\(|featureId\s*===|\.code\s*===/)
  assert.ok(!quick.includes(carriers.DISPLAY_ONLY_PREFECTURE_BY_YEAR[1980][0]), 'QuickSearch must not inline carrier featureIds')
  assert.ok(!quick.includes(carriers.DISPLAY_ONLY_PREFECTURE_BY_YEAR[1997][0]), 'QuickSearch must not inline 1997 carrier featureIds')
  assert.match(script, /const CARRIER_YEARS = new Set\(\[1980, 1981, 1982, 1983, 1984, 1985, 1986, 1987, 1988, 1989, 1997\]\)/)

  // 过滤后空列表必须落到 empty，且 active 复位
  assert.match(script, /results\.value = rows/)
  assert.match(script, /active\.value = rows\.length \? 0 : -1/)
  assert.match(script, /state\.value = rows\.length \? 'results' : 'empty'/)
  // 请求一开始即清空旧结果（失败不回填）
  assert.match(script, /results\.value = \[\]/)
})

test('real isDisplayOnlyPrefecture drops exact carrier rows only, never same-name/code history', () => {
  assert.equal(carriers.DISPLAY_ONLY_PREFECTURE_TOTAL, 212)
  let registered = 0
  for (const year of carriers.DISPLAY_ONLY_PREFECTURE_YEARS) {
    const ids = carriers.DISPLAY_ONLY_PREFECTURE_BY_YEAR[year]
    registered += ids.length
    for (const featureId of ids) {
      assert.equal(carriers.isDisplayOnlyPrefecture({ featureId, year, level: 'prefecture', name: '覆盖' }), true)
      assert.equal(carriers.isDisplayOnlyPrefecture({ featureId, year: String(year), level: 'prefecture' }), true)
      assert.equal(carriers.isDisplayOnlyPrefecture({ featureId, year, level: 'county' }), false)
      assert.equal(carriers.isDisplayOnlyPrefecture({ featureId, year: null, level: 'prefecture' }), false)
    }
  }
  assert.equal(registered, 212)

  const carrierId = carriers.DISPLAY_ONLY_PREFECTURE_BY_YEAR[1980][0]
  const sameNameRows = [
    // 注册载体行：应被移除
    { name: '覆盖', level: 'prefecture', year: 1980, featureId: carrierId, code: '370000', provinceCode: '370000' },
    // 同名同码普通历史行（不同 featureId）：必须保留
    { name: '覆盖', level: 'prefecture', year: 1980, featureId: 'a'.repeat(64), code: '370000', provinceCode: '370000' },
    { name: '覆盖', level: 'prefecture', year: 1980, featureId: 'b'.repeat(64), code: '370000', provinceCode: '370000' },
    // 同 featureId 但不同年份/层级：必须保留
    { name: '覆盖', level: 'prefecture', year: 1979, featureId: carrierId, code: '370000', provinceCode: '370000' },
    { name: '覆盖', level: 'county', year: 1980, featureId: carrierId, code: '370000', provinceCode: '370000' }
  ]
  const kept = sameNameRows.filter((row) => !carriers.isDisplayOnlyPrefecture(row))
  assert.equal(kept.length, 4)
  assert.equal(kept.some((row) => row.featureId === carrierId && row.year === 1980 && row.level === 'prefecture'), false)
  assert.ok(kept.includes(sameNameRows[1]) && kept.includes(sameNameRows[2]))
  assert.ok(kept.includes(sameNameRows[3]) && kept.includes(sameNameRows[4]))

  // 模拟 q=覆盖：35 条中 30 条注册载体，其余 5 条同名普通行必须留下
  const carrierPool = []
  for (const year of carriers.DISPLAY_ONLY_PREFECTURE_YEARS) {
    for (const featureId of carriers.DISPLAY_ONLY_PREFECTURE_BY_YEAR[year]) {
      carrierPool.push({ name: '覆盖', level: 'prefecture', year, featureId, code: '370000' })
    }
  }
  assert.ok(carrierPool.length >= 30)
  const ordinary = Array.from({ length: 5 }, (_, index) => ({
    name: '覆盖', level: 'prefecture', year: 1980, featureId: `${String(index).padStart(64, 'c')}`, code: '370000'
  }))
  const mixed = [...carrierPool.slice(0, 30), ...ordinary]
  const mixedKept = mixed.filter((row) => !carriers.isDisplayOnlyPrefecture(row))
  assert.equal(mixedKept.length, 5)
  assert.deepEqual(mixedKept, ordinary)

  // 模拟 q=110000：3 条中 1 条注册载体
  const carrier110 = carrierPool[5]
  const rows110 = [
    carrier110,
    { name: '北京市', level: 'prefecture', year: 1980, featureId: 'd'.repeat(64), code: '110000' },
    { name: '北京', level: 'province', year: 1980, featureId: 'e'.repeat(64), code: '110000' }
  ]
  const kept110 = rows110.filter((row) => !carriers.isDisplayOnlyPrefecture(row))
  assert.equal(kept110.length, 2)
  assert.equal(kept110.includes(carrier110), false)
})

/* ------------------------------------------------------------------ */
/* Minimal Vue reactivity shim for exercising the real <script setup>. */
/* ------------------------------------------------------------------ */
function createRuntime() {
  const watchers = []
  const dirty = new Set()
  let flushing = false
  const mounted = []
  const unmounted = []
  const assignedUrls = []
  const keydownHandlers = []

  function schedule() {
    for (const watcher of watchers) dirty.add(watcher)
    if (flushing) return
    flushing = true
    try {
      while (dirty.size) {
        const batch = [...dirty]
        dirty.clear()
        for (const watcher of batch) runWatcher(watcher)
      }
    } finally {
      flushing = false
    }
  }

  function runWatcher(watcher) {
    const next = watcher.isArray ? watcher.list.map((item) => item.value) : watcher.list[0].value
    const changed = watcher.isArray
      ? next.some((value, index) => !Object.is(value, watcher.prev[index]))
      : !Object.is(next, watcher.prev)
    if (!changed) return
    const old = watcher.prev
    watcher.prev = watcher.isArray ? [...next] : next
    if (watcher.cleanup) {
      const cleanup = watcher.cleanup
      watcher.cleanup = null
      try { cleanup() } catch { /* ignore */ }
    }
    watcher.cb(next, old, (fn) => { watcher.cleanup = fn })
  }

  function ref(initial) {
    return {
      _v: initial,
      get value() { return this._v },
      set value(next) {
        if (!Object.is(next, this._v)) {
          this._v = next
          schedule()
        }
      }
    }
  }

  function watch(source, cb) {
    const isArray = Array.isArray(source)
    const list = isArray ? source : [source]
    watchers.push({
      list,
      isArray,
      cb,
      prev: isArray ? list.map((item) => item.value) : list[0].value,
      cleanup: null
    })
    return () => {}
  }

  const nextTick = (fn) => Promise.resolve().then(() => fn?.())

  const windowMock = { location: { assign: (url) => { assignedUrls.push(url) } } }
  const documentMock = {
    activeElement: null,
    body: { style: { overflow: '' } },
    addEventListener(type, handler) { if (type === 'keydown') keydownHandlers.push(handler) },
    removeEventListener(type, handler) {
      if (type === 'keydown') {
        const index = keydownHandlers.indexOf(handler)
        if (index >= 0) keydownHandlers.splice(index, 1)
      }
    },
    getElementById() { return null },
    querySelectorAll() { return [] }
  }

  const fetchCalls = []
  let responderQueue = []
  let loadCalls = 0
  let loaderImpl = null

  function fetchMock(url, init = {}) {
    const call = { url: String(url), init, aborted: false }
    fetchCalls.push(call)
    init.signal?.addEventListener('abort', () => { call.aborted = true })
    const responder = responderQueue.shift()
    if (!responder) return Promise.reject(new Error('unexpected fetch'))
    return responder(call)
  }

  const runtime = {
    ref, watch, nextTick, onMounted: (fn) => mounted.push(fn), onBeforeUnmount: (fn) => unmounted.push(fn),
    window: windowMock,
    document: documentMock,
    HTMLElement: class HTMLElement {},
    Element: class Element {},
    getComputedStyle: () => ({ visibility: 'visible' }),
    fetch: fetchMock,
    loadCarrierModule: () => {
      loadCalls += 1
      if (loaderImpl) return loaderImpl(loadCalls)
      return Promise.resolve(carriers)
    },
    get fetchCalls() { return fetchCalls },
    get loadCalls() { return loadCalls },
    get assignedUrls() { return assignedUrls },
    get keydownHandlers() { return keydownHandlers },
    get mounted() { return mounted },
    get unmounted() { return unmounted },
    setResponders(list) { responderQueue = [...list] },
    setLoader(fn) { loaderImpl = fn }
  }
  return runtime
}

function buildModuleSource() {
  let source = script
  source = source.replace(/^import\s+\{[^}]*\}\s+from\s+'vue'\s*$/m, '')
  assert.ok(!source.includes("from 'vue'"), 'vue import should be replaced by runtime shim')
  source = source.replace(
    /const props = defineProps\(\{ fallbackFocus: \{ type: Object, default: null \} \}\)/,
    'const props = { fallbackFocus: null }'
  )
  assert.ok(!source.includes('defineProps'), 'defineProps should be replaced')
  source = source.replace(/await import\('\.\.\/atlas\/displayCarriers\.js'\)/g, 'await globalThis.__loadCarrierModule()')
  assert.ok(!source.includes("import('../atlas/displayCarriers.js')"), 'dynamic import should be routed to the test loader')
  source += '\nexport { show, close, onInputKey, onGlobalKey, trapFocus, retrySearch, state, results, query, open, active, errorMessage, slow, input, dialog, trigger }\n'
  return `const { ref, watch, nextTick, onMounted, onBeforeUnmount } = globalThis.__vueRuntime\n${source}`
}

async function createEnv() {
  const runtime = createRuntime()
  globalThis.__vueRuntime = runtime
  globalThis.__loadCarrierModule = runtime.loadCarrierModule
  globalThis.window = runtime.window
  globalThis.document = runtime.document
  globalThis.HTMLElement = runtime.HTMLElement
  globalThis.Element = runtime.Element
  globalThis.getComputedStyle = runtime.getComputedStyle
  globalThis.fetch = runtime.fetch
  const file = path.join(tmpDir, `quicksearch-${++moduleSeq}.mjs`)
  fs.writeFileSync(file, buildModuleSource(), 'utf8')
  const mod = await import(pathToFileURL(file).href)
  for (const fn of runtime.mounted) fn()
  return { runtime, mod }
}

function okResponse(results, status = 200) {
  return async () => ({
    status,
    ok: status >= 200 && status < 300,
    async json() { return { results } }
  })
}

function deferred() {
  let resolve
  let reject
  const promise = new Promise((res, rej) => { resolve = res; reject = rej })
  return { promise, resolve, reject }
}

function pendingResponse() {
  const gate = deferred()
  const responder = (call) => new Promise((resolve, reject) => {
    call.init.signal?.addEventListener('abort', () => {
      reject(Object.assign(new Error('aborted'), { name: 'AbortError' }))
    }, { once: true })
    gate.promise.then(
      (results) => resolve({ status: 200, ok: true, async json() { return { results } } }),
      reject
    )
  })
  return { responder, resolve: (results) => gate.resolve(results), reject: (err) => gate.reject(err) }
}

const keyEvent = (key, extra = {}) => ({
  key,
  isComposing: false,
  defaultPrevented: false,
  preventDefault() { this.defaultPrevented = true },
  ...extra
})

test('idle dialog and Ctrl+K shortcut do not issue network or loader calls', async () => {
  const env = await createEnv()
  const { mod } = env
  assert.equal(env.runtime.fetchCalls.length, 0)
  assert.equal(env.runtime.loadCalls, 0)

  // Ctrl+K opens, Escape closes; no query means no fetch
  const openEvent = keyEvent('k', { ctrlKey: true, metaKey: false, altKey: false, shiftKey: false })
  env.runtime.keydownHandlers[0](openEvent)
  assert.equal(openEvent.defaultPrevented, true)
  assert.equal(mod.open.value, true)
  assert.equal(mod.state.value, 'idle')
  const closeEvent = keyEvent('Escape')
  env.runtime.keydownHandlers[0](closeEvent)
  assert.equal(mod.open.value, false)
  assert.equal(env.runtime.fetchCalls.length, 0)
  assert.equal(env.runtime.loadCalls, 0)

  // Whitespace-only query stays idle as well
  mod.open.value = true
  mod.query.value = '   '
  await wait(DEBOUNCE_WAIT)
  assert.equal(env.runtime.fetchCalls.length, 0)
  assert.equal(mod.state.value, 'idle')
  assert.equal(env.runtime.loadCalls, 0)
})

test('successful search filters exact carriers, keeps look-alikes, and loads module once', async () => {
  const env = await createEnv()
  const { mod } = env
  const carrierId = carriers.DISPLAY_ONLY_PREFECTURE_BY_YEAR[1980][0]
  const carrierId2 = carriers.DISPLAY_ONLY_PREFECTURE_BY_YEAR[1997][0]
  const rows = [
    { name: '覆盖', level: 'prefecture', year: 1980, featureId: carrierId, code: '370000', provinceCode: '370000' },
    { name: '覆盖', level: 'prefecture', year: 1997, featureId: carrierId2, code: '370000', provinceCode: '370000' },
    { name: '覆盖', level: 'prefecture', year: 1980, featureId: '1'.repeat(64), code: '370000', provinceCode: '370000' },
    { name: '覆盖', level: 'prefecture', year: 1980, featureId: carrierId, code: '370000', provinceCode: '370000' },
    { name: '覆盖', level: 'prefecture', year: 1979, featureId: carrierId, code: '370000', provinceCode: '370000' },
    { name: '覆盖', level: 'county', year: 1980, featureId: carrierId, code: '370000', provinceCode: '370000' }
  ]
  // 第 4 行是同年同 featureId 同 level 的重复载体行，也会被精确移除
  env.runtime.setResponders([okResponse(rows)])
  mod.open.value = true
  mod.query.value = '覆盖'
  await wait(DEBOUNCE_WAIT)

  assert.equal(env.runtime.fetchCalls.length, 1)
  assert.match(env.runtime.fetchCalls[0].url, /^\/api\/search\?q=/)
  assert.equal(env.runtime.loadCalls, 1)
  assert.equal(mod.state.value, 'results')
  assert.equal(mod.active.value, 0)
  assert.equal(mod.results.value.length, 3)
  assert.deepEqual(mod.results.value.map((row) => row.featureId), ['1'.repeat(64), carrierId, carrierId])
  assert.deepEqual(mod.results.value.map((row) => `${row.year}/${row.level}`), ['1980/prefecture', '1979/prefecture', '1980/county'])
})

test('all-carrier results report empty, and non-candidate rows never trigger the import', async () => {
  const env = await createEnv()
  const { mod } = env
  const carrierId = carriers.DISPLAY_ONLY_PREFECTURE_BY_YEAR[1983][0]
  env.runtime.setResponders([
    okResponse([{ name: '覆盖', level: 'prefecture', year: 1983, featureId: carrierId, code: '370000' }]),
    okResponse([
      { name: '某县', level: 'county', year: 1983, featureId: carrierId, code: '370001' },
      { name: '某区', level: 'prefecture', year: 1990, featureId: carrierId, code: '370002' },
      { name: '某市', level: 'prefecture', year: 2000, featureId: '2'.repeat(64), code: '370003' }
    ])
  ])
  mod.open.value = true
  mod.query.value = '覆盖'
  await wait(DEBOUNCE_WAIT)
  assert.equal(mod.state.value, 'empty')
  assert.equal(mod.results.value.length, 0)
  assert.equal(mod.active.value, -1)
  assert.equal(env.runtime.loadCalls, 1)

  mod.query.value = '某'
  await wait(DEBOUNCE_WAIT)
  assert.equal(env.runtime.loadCalls, 1, 'county/other-year rows must not load the carrier module')
  assert.equal(mod.state.value, 'results')
  assert.equal(mod.results.value.length, 3)
  assert.equal(mod.active.value, 0)
})

test('stale responses never land, including across the dynamic import await', async () => {
  const env = await createEnv()
  const { mod } = env
  const carrierId = carriers.DISPLAY_ONLY_PREFECTURE_BY_YEAR[1985][0]
  const first = pendingResponse()
  const rowB = { name: '乙', level: 'province', year: 2020, featureId: 'b'.repeat(64), code: '110000' }
  env.runtime.setResponders([first.responder, okResponse([rowB])])

  mod.open.value = true
  mod.query.value = '甲'
  await wait(DEBOUNCE_WAIT)
  assert.equal(env.runtime.fetchCalls.length, 1)

  mod.query.value = '乙'
  await wait(DEBOUNCE_WAIT)
  assert.equal(env.runtime.fetchCalls.length, 2)
  assert.equal(env.runtime.fetchCalls[0].aborted, true)
  assert.equal(mod.state.value, 'results')
  assert.deepEqual(mod.results.value, [rowB])

  first.resolve([{ name: '甲', level: 'province', year: 2020, featureId: 'a'.repeat(64), code: '110000' }])
  await wait(30)
  assert.deepEqual(mod.results.value, [rowB], 'late response from query A must be ignored')

  // 动态 import 挂起期间切换查询：旧结果不得在 import resolve 后落地
  const importGate = deferred()
  env.runtime.setLoader(() => importGate.promise)
  const rowD = { name: '丁', level: 'province', year: 2021, featureId: 'd'.repeat(64), code: '320000' }
  env.runtime.setResponders([
    okResponse([{ name: '丙', level: 'prefecture', year: 1985, featureId: carrierId, code: '320000' }]),
    okResponse([rowD])
  ])
  mod.query.value = '丙'
  await wait(DEBOUNCE_WAIT)
  assert.equal(mod.state.value, 'loading')
  mod.query.value = '丁'
  await wait(DEBOUNCE_WAIT)
  assert.equal(mod.state.value, 'results')
  assert.deepEqual(mod.results.value, [rowD])
  importGate.resolve(carriers)
  await wait(30)
  assert.deepEqual(mod.results.value, [rowD], 'stale carrier-filtered response must not overwrite newer results')
  assert.equal(mod.state.value, 'results')
})

test('failures never backfill the previous result list and clear keyboard selection', async () => {
  const env = await createEnv()
  const { mod } = env
  const goodRow = { name: '甲', level: 'province', year: 2020, featureId: 'a'.repeat(64), code: '110000' }
  env.runtime.setResponders([
    okResponse([goodRow]),
    async () => ({ status: 500, ok: false, async json() { return { error: 'boom' } } })
  ])
  mod.open.value = true
  mod.query.value = '甲'
  await wait(DEBOUNCE_WAIT)
  assert.deepEqual(mod.results.value, [goodRow])
  mod.onInputKey(keyEvent('ArrowDown'))
  assert.equal(mod.active.value, 0)
  assert.equal(mod.active.value, 0)

  mod.query.value = '乙'
  await wait(DEBOUNCE_WAIT)
  assert.equal(mod.state.value, 'error')
  assert.equal(mod.results.value.length, 0, 'failed search must not show previous results')
  assert.equal(mod.active.value, -1)
  mod.onInputKey(keyEvent('ArrowDown'))
  mod.onInputKey(keyEvent('Enter'))
  assert.equal(env.runtime.assignedUrls.length, 0)

  // 过滤模块加载失败同样进入错误态，不回填旧结果、不泄漏未过滤数据
  const carrierId = carriers.DISPLAY_ONLY_PREFECTURE_BY_YEAR[1986][0]
  env.runtime.setLoader(() => Promise.reject(new Error('chunk load failed')))
  env.runtime.setResponders([
    okResponse([
      { name: '覆盖', level: 'prefecture', year: 1986, featureId: carrierId, code: '370000' },
      { name: '覆盖', level: 'prefecture', year: 1986, featureId: '3'.repeat(64), code: '370000' }
    ])
  ])
  mod.query.value = '覆盖'
  await wait(DEBOUNCE_WAIT)
  assert.equal(mod.state.value, 'error')
  assert.equal(mod.results.value.length, 0)
  assert.equal(mod.active.value, -1)
})

test('keyboard navigation only walks filtered rows and never targets removed carriers', async () => {
  const env = await createEnv()
  const { mod } = env
  const carrierId = carriers.DISPLAY_ONLY_PREFECTURE_BY_YEAR[1988][0]
  const visible = [
    { name: '普通一', level: 'prefecture', year: 1988, featureId: '4'.repeat(64), provinceCode: '370000', code: '370100' },
    { name: '普通二', level: 'prefecture', year: 1988, featureId: '5'.repeat(64), provinceCode: '370000', code: '370200' }
  ]
  const rows = [
    { name: '覆盖', level: 'prefecture', year: 1988, featureId: carrierId, provinceCode: '370000', code: '370000' },
    visible[0],
    { name: '覆盖', level: 'prefecture', year: 1988, featureId: carrierId, provinceCode: '370000', code: '370001' },
    visible[1]
  ]
  env.runtime.setResponders([okResponse(rows)])
  mod.open.value = true
  mod.query.value = '普通'
  await wait(DEBOUNCE_WAIT)
  assert.equal(mod.results.value.length, 2)
  assert.equal(mod.active.value, 0)

  mod.onInputKey(keyEvent('ArrowDown'))
  assert.equal(mod.active.value, 1)
  mod.onInputKey(keyEvent('ArrowDown'))
  assert.equal(mod.active.value, 0)
  mod.onInputKey(keyEvent('ArrowUp'))
  assert.equal(mod.active.value, 1)
  mod.onInputKey(keyEvent('Enter'))
  assert.equal(env.runtime.assignedUrls.length, 1)
  const url = new URL(env.runtime.assignedUrls[0], 'http://localhost')
  assert.equal(url.pathname, '/atlas/')
  assert.equal(url.searchParams.get('featureId'), visible[1].featureId)
  assert.equal(url.searchParams.get('year'), '1988')
  assert.equal(url.searchParams.get('level'), 'prefecture')
  assert.notEqual(url.searchParams.get('featureId'), carrierId)

  // New query resets index; Enter before selection does nothing
  env.runtime.setResponders([okResponse([visible[0]])])
  mod.query.value = '新'
  assert.equal(mod.results.value.length, 0)
  assert.equal(mod.active.value, -1)
  await wait(DEBOUNCE_WAIT)
  assert.equal(mod.active.value, 0)
  assert.equal(mod.results.value[0], visible[0])
})

test('QuickSearch template keeps result href contract and accessible states', () => {
  assert.match(script, /return `\/atlas\/\?\$\{params\.toString\(\)\}`/)
  assert.match(script, /year: String\(item\.year \?\? ''\)/)
  assert.match(script, /province: String\(item\.provinceCode \?\? ''\)/)
  assert.match(script, /level: String\(item\.level \?\? ''\)/)
  assert.match(script, /featureId: String\(item\.featureId \?\? ''\)/)
  assert.match(template, /role="dialog"/)
  assert.match(template, /role="combobox"/)
  assert.match(template, /role="listbox"/)
  assert.match(template, /role="option"/)
  assert.match(template, /aria-activedescendant/)
  assert.match(template, /aria-busy/)
  assert.match(template, /data-testid="quicksearch-loading"/)
  assert.match(template, /data-testid="quicksearch-empty"/)
  assert.match(template, /data-testid="quicksearch-error"/)
})
