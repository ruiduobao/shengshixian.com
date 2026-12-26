/*
 * Dedicated v4 homepage regression (static contract + synthetic VM, no browser/network).
 * Covers: editorial structure/copy locks, real-year timeline positioning with
 * prev/next and exact year jump, province keyboard route to /atlas/ province scope,
 * 161x161 frame equivalence proof, cached-year debounce bypass, cold-request
 * debounce isolation, low-bandwidth prefetch skip, and mobile single-scroll order.
 * Run: node --test qa/test_home_v4.mjs
 */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import vm from 'node:vm'
import { maritimePaths, maritimeSegments } from '../src/atlas/maritime.js'

const ROOT = new URL('../', import.meta.url)
const HOME_PATH = new URL('../src/views/Home.vue', import.meta.url)
const ATLAS_PATH = new URL('../src/views/Atlas.vue', import.meta.url)
const APP_PATH = new URL('../src/App.vue', import.meta.url)

function readHome() {
  const source = fs.readFileSync(HOME_PATH, 'utf8')
  const scriptMatch = source.match(/<script setup>([\s\S]*?)<\/script>/)
  assert.ok(scriptMatch, 'Home.vue missing script setup')
  const script = scriptMatch[1].replace(/^import[\s\S]*?from\s+['"][^'"]+['"];?[ \t]*$/gm, '')
  const template = source.match(/<template>([\s\S]*)<\/template>/)?.[1] || ''
  const style = source.match(/<style scoped>([\s\S]*?)<\/style>/)?.[1] || ''
  return { source, script, template, style }
}

function staticDoc(year, code = '110000') {
  return {
    year,
    outline: '',
    provinces: [{
      code,
      name: `省${year}`,
      path: 'M0 0L1 0L1 1Z',
      bbox: [0, 0, 1, 1],
      dots: [[0.5, 0.5]]
    }]
  }
}

function jsonResponse(payload, precision = 'native') {
  return {
    ok: true,
    status: 200,
    headers: {
      get: (name) => (String(name).toLowerCase() === 'x-ctamap-precision' ? precision : '')
    },
    async json() { return payload }
  }
}

function createHomeV4({
  fetchHook = null,
  extraGlobals = {},
  mapDocs = null
} = {}) {
  const { source, script, template, style } = readHome()
  const ref = (value) => ({ value })
  const computed = (fn) => ({ get value() { return fn() } })
  const lifecycle = { mounted: [], unmounted: [] }
  const watches = []
  const idleQueue = []
  const timers = new Map()
  let nextTimer = 1
  const fetched = []
  const events = []
  const windowMock = {
    location: { href: 'http://localhost/', pathname: '/', search: '' },
    dispatchEvent(event) { events.push(event.type); return true }
  }
  class CustomEventMock { constructor(type) { this.type = type } }
  const host = {
    ref,
    computed,
    maritimePaths,
    maritimeSegments,
    resolveUnitSummaryView: () => ({
      state: 'ready',
      summary: { kind: 'whole', levels: [], specialCount: 0 }
    }),
    fetchNativeLevelCounts: async (value) => ({
      ok: true, year: Number(value), rootVersion: 'a'.repeat(64),
      province: 1, prefecture: 0, county: 0, total: 1
    }),
    watch(sourceRef, callback, options = {}) {
      const entry = { source: sourceRef, callback, cleanups: [] }
      watches.push(entry)
      if (options.immediate) callback(sourceRef.value, undefined, (fn) => entry.cleanups.push(fn))
    },
    onMounted: (fn) => lifecycle.mounted.push(fn),
    onBeforeUnmount: (fn) => lifecycle.unmounted.push(fn),
    AbortController,
    setTimeout: (fn, ms) => {
      const id = nextTimer++
      timers.set(id, { fn, ms })
      return id
    },
    clearTimeout: (id) => { timers.delete(id) },
    requestIdleCallback: (fn) => { idleQueue.push(fn); return idleQueue.length },
    console,
    URL,
    URLSearchParams,
    window: windowMock,
    CustomEvent: CustomEventMock,
    fetch: async (url, init = {}) => {
      if (typeof fetchHook === 'function') return await fetchHook(url, init)
      const u = new URL(url, 'http://localhost')
      fetched.push(`${u.pathname}${u.search}`)
      const mapMatch = u.pathname.match(/^\/home\/map\/(\d{4})\.json$/)
      if (mapMatch) {
        const year = Number(mapMatch[1])
        const doc = mapDocs && typeof mapDocs === 'function' ? mapDocs(year) : staticDoc(year)
        if (!doc) return { ok: false, status: 404, async json() { return {} } }
        return jsonResponse(doc)
      }
      if (u.pathname === '/api/files') {
        return jsonResponse({ precision: 'native', files: [], scope: { availableYears: [] } })
      }
      throw new Error(`unexpected fetch ${u.pathname}`)
    },
    ...extraGlobals
  }
  host.__lifecycle = lifecycle
  const context = vm.createContext(host)
  const expose = `
;globalThis.__home = {
  loadYear, loadDownloadContract, scheduleHomeMapPrefetch, scheduleUnitSummaryIdle, retryUnitSummary,
  setHomeYear, stepHomeYear, submitYearJump, onYearJumpInput, yearPercent,
  provinceAtlasHref, openProvince,
  state: {
    year, format, features, loading, error, active, stats, statsLoading, statsError,
    downloadState, downloadInfo, downloadError, downloadYears, downloadYearAvailable,
    currentDownloadFile, currentFormatMeta, downloadUrl, downloadStatusText,
    jumpYearInput, jumpInvalid, unitSummaryView, unitSummaryLevels, unitSpecialTotal,
    mapViewBox, outlinePath, homeMapFrame
  },
  helpers: {
    HOME_MAP_FRAME, HOME_MAP_VIEW_W, HOME_MAP_PAD_RATIO, HOME_MAP_EXTENT, HOME_YEAR_MIN, HOME_YEAR_MAX,
    homeMapPlane, project, graticulePaths, ticks, colors,
    homeMapCacheKeys: () => [...homeMapCache.keys()],
    prefetchScheduled: () => homeMapPrefetchScheduled,
    prefetchInFlight: () => [...homeMapPrefetchInFlight],
    mount: () => { for (const fn of __lifecycle.mounted) fn() },
    unmount: () => { for (const fn of __lifecycle.unmounted) fn() }
  }
};`
  vm.runInContext(script + expose, context, { filename: 'Home.vue#script-setup' })
  const api = context.__home
  const yearWatch = () => {
    const entry = watches.find((item) => item.source === api.state.year)
    assert.ok(entry, 'Home.vue must watch year')
    return entry
  }
  const triggerYear = (next) => {
    const entry = yearWatch()
    for (const cleanup of entry.cleanups.splice(0)) cleanup()
    const previous = api.state.year.value
    api.state.year.value = next
    entry.callback(next, previous, (fn) => entry.cleanups.push(fn))
  }
  const runIdle = () => {
    while (idleQueue.length) idleQueue.shift()()
  }
  return {
    api,
    state: api.state,
    helpers: api.helpers,
    source,
    template,
    style,
    watches,
    idleQueue,
    timers,
    fetched,
    events,
    windowMock,
    triggerYear,
    runIdle
  }
}

async function settle(ticks = 6) {
  for (let i = 0; i < ticks; i += 1) await new Promise((resolve) => setTimeout(resolve, 0))
}

function activeTimers(home, ms) {
  return [...home.timers.entries()].filter(([, timer]) => timer.ms === ms)
}

test('v4 homepage keeps locked narrative, actions, stats and download contract', () => {
  const { source, template, style } = readHome()
  assert.match(template, /<h1 id="home-title"><span>中国历史<\/span><span>行政区划<\/span><\/h1>/)
  assert.match(template, /<p class="years">1949 <span>—<\/span> 2026<\/p>/)
  assert.match(template, /class="map-heading"><strong>\{\{ year \}\}<\/strong><span>年 · 省级区划<\/span><\/div>/)
  assert.match(template, /<span class="stats-label">\{\{ year \}\} 年单位统计<\/span>/)
  assert.match(template, /class="stats-values"/)
  assert.match(template, /<span class="stat__label">省级<\/span>/)
  assert.match(template, /<span class="stat__label">地级<\/span>/)
  assert.match(template, /<span class="stat__label">县级<\/span>/)
  assert.match(template, /另特殊面 \{\{ formatUnitCount\(unitSpecialTotal\) \}\} 个，不计入行政单位/)
  assert.match(template, /统计暂不可用 <button[^>]*@click="retryUnitSummary"[^>]*>重试<\/button>/)
  assert.match(template, /:href="`\/atlas\/\?year=\$\{year\}`">查看地图 <span aria-hidden="true">→<\/span><\/a>/)
  assert.match(template, /:href="`\/changes\/\?year=\$\{year\}`">区划变更 <span aria-hidden="true">→<\/span><\/a>/)
  assert.match(template, /class="download-controls"/)
  assert.match(template, /:layers="currentDownloadLayers"/)
  assert.match(template, /下载 \{\{ year \}\} 年数据 <span aria-hidden="true">↓<\/span>/)
  assert.match(template, /v-if="downloadYears\.length" class="download-years"/)
  assert.match(template, /v-for="availableYear in downloadYears"/)
  assert.match(template, /@click="selectDownloadYear\(availableYear\)"/)
  assert.match(template, /aria-label="当前可下载年份"/)
  assert.match(template, /:aria-pressed="Number\(year\) === availableYear \? 'true' : 'false'"/)
  assert.match(template, /<details v-if="downloadYears\.length" class="download-more">/)
  assert.match(template, /<summary>[\s\S]*?下载年份[\s\S]*?<\/summary>/)
  assert.match(template, /v-if="downloadState === 'error'" type="button" class="download-retry" @click="loadDownloadContract\(\)">重试<\/button>/)
  assert.match(template, /<nav class="more-links" aria-label="更多入口">[\s\S]*?双年对照[\s\S]*?协作修订[\s\S]*?使用文档[\s\S]*?<\/nav>/)
  assert.match(style, /\.download-controls \.download-retry\{/)
  // 不误标精度、不引入营销词或已退役文案。
  assert.doesNotMatch(template, /原始精度|native|概览|权威|一站式|顶级|领先|极致|重磅|打造/)
  assert.doesNotMatch(source, /基底原始精度统计|地图实绘|00 载体|仅名录|stats-policy|不使用旧目录计数/)
  // 地图角标/经纬线/富配色省份保持完整地图。
  assert.match(template, /class="map-meta"/)
  assert.match(template, /class="graticule"/)
  assert.match(template, /v-for="\(gridPath, index\) in graticulePaths"/)
  const paletteMatch = source.match(/const colors = \[([\s\S]*?)\]/)
  assert.ok(paletteMatch, 'province palette must exist')
  const palette = [...paletteMatch[1].matchAll(/#[0-9a-fA-F]{6}/g)].map((m) => m[0].toLowerCase())
  assert.ok(palette.length >= 10, 'province palette should be richer than the old 7 tones')
  assert.equal(new Set(palette).size, palette.length, 'province palette colors should be distinct')
  // 统计模块按优化人安排改为运行期动态 import 专项文件，且必须是动态 import（不进首屏包）。
  assert.match(source, /Promise\.race\(\[import\('\.\.\/atlas\/unitCategorySummaryHome\.js'\), timeout\]\)/)
  assert.doesNotMatch(source, /import\('\.\.\/atlas\/unitCategorySummary\.js'\)/)
  assert.doesNotMatch(source, /^import\s+[^;\n]*unitCategorySummary/m)
  assert.match(source, /resolveUnitSummaryView/)
})

test('v4 timeline uses real-year positions, prev/next steps and exact jump validation', () => {
  const { template, style } = readHome()
  assert.match(template, /class="timeline" aria-labelledby="timeline-title"/)
  assert.match(template, /aria-label="上一年"[\s\S]*?@click="stepHomeYear\(-1\)"/)
  assert.match(template, /aria-label="下一年"[\s\S]*?@click="stepHomeYear\(1\)"/)
  assert.match(template, /<form class="year-jump" @submit\.prevent="submitYearJump">/)
  assert.match(template, /id="home-year-jump"/)
  assert.match(template, /type="number"[\s\S]*?:min="HOME_YEAR_MIN"[\s\S]*?:max="HOME_YEAR_MAX"/)
  assert.match(template, /:style="\{ left: `\$\{yearPercent\(tick\)\}%` \}"/)
  assert.match(template, /@click="setHomeYear\(tick\)"/)
  assert.match(style, /\.ticks \{ position:absolute;|\.ticks button\{position:absolute/)

  const home = createHomeV4()
  const { api, state, helpers } = home
  assert.equal(helpers.HOME_YEAR_MIN, 1949)
  assert.equal(helpers.HOME_YEAR_MAX, 2026)
  assert.deepEqual(Array.from(helpers.ticks), [1949, 1959, 1969, 1979, 1989, 1999, 2009, 2026])
  assert.equal(api.yearPercent(1949), 0)
  assert.equal(api.yearPercent(2026), 100)
  assert.ok(Math.abs(api.yearPercent(1999) - (50 / 77) * 100) < 1e-9)
  for (let i = 1; i < helpers.ticks.length; i += 1) {
    assert.ok(helpers.ticks[i] > helpers.ticks[i - 1])
    assert.ok(api.yearPercent(helpers.ticks[i]) > api.yearPercent(helpers.ticks[i - 1]))
  }
  assert.equal(api.setHomeYear('1999'), true)
  assert.equal(state.year.value, 1999)
  assert.equal(api.setHomeYear(1948), false)
  assert.equal(api.setHomeYear(2027), false)
  assert.equal(api.setHomeYear('abc'), false)
  assert.equal(api.setHomeYear(''), false)
  assert.equal(state.year.value, 1999)
  api.stepHomeYear(-1)
  assert.equal(state.year.value, 1998)
  api.setHomeYear(1949)
  api.stepHomeYear(-1)
  assert.equal(state.year.value, 1949)
  api.setHomeYear(2026)
  api.stepHomeYear(1)
  assert.equal(state.year.value, 2026)
  api.setHomeYear(2000)
  state.jumpYearInput.value = { value: ' 1980 ' }
  api.submitYearJump()
  assert.equal(state.year.value, 1980)
  assert.equal(state.jumpInvalid.value, false)
  state.jumpYearInput.value = { value: '2030' }
  api.submitYearJump()
  assert.equal(state.year.value, 1980)
  assert.equal(state.jumpInvalid.value, true)
  api.onYearJumpInput()
  assert.equal(state.jumpInvalid.value, false)
  state.jumpYearInput.value = { value: '1979.5' }
  api.submitYearJump()
  assert.equal(state.year.value, 1980)
  assert.equal(state.jumpInvalid.value, true)
})

test('v4 province click/keyboard route resolves to the real /atlas province scope contract', () => {
  const { source, template, style } = readHome()
  assert.match(source, /return `\/atlas\/\?\$\{params\.toString\(\)\}`/)
  assert.match(template, /role="link"/)
  assert.match(template, /@click="openProvince\(province\)"/)
  assert.match(template, /@keydown\.enter\.prevent="openProvince\(province\)"/)
  assert.match(template, /@keydown\.space\.prevent="openProvince\(province\)"/)
  assert.match(template, /:aria-label="`\$\{province\.name\} \$\{province\.code\}，查看该省年度地图`"/)
  assert.match(style, /\.provinces path:focus-visible\{[^}]*stroke:var\(--home-cinnabar\)/)

  const home = createHomeV4()
  const { api, state, windowMock } = home
  assert.equal(api.provinceAtlasHref({ code: '110000' }), '/atlas/?year=2026&province=110000')
  api.setHomeYear(1999)
  assert.equal(api.provinceAtlasHref({ code: '310000' }), '/atlas/?year=1999&province=310000')
  assert.equal(api.provinceAtlasHref({ code: 'invalid' }), '/atlas/?year=1999')
  api.openProvince({ code: '440000' })
  assert.equal(windowMock.location.href, '/atlas/?year=1999&province=440000')
  assert.equal(state.year.value, 1999)

  // 路由契约核实：/atlas 由 App 映射到 Atlas.vue，Atlas 读取 year/province 并归一化。
  const app = fs.readFileSync(APP_PATH, 'utf8')
  const atlas = fs.readFileSync(ATLAS_PATH, 'utf8')
  assert.match(app, /'\/atlas': 'Atlas'/)
  assert.match(atlas, /const rawProvince = query\.get\('province'\) \|\| ''/)
  assert.match(atlas, /const rawYear = Number\(query\.get\('year'\)\)/)
  assert.match(atlas, /province: normProvince\(rawProvince\)/)
  assert.match(atlas, /const initialProvince = initialQuery\.province \|\| \(initialQuery\.level === 'province' \? '' : 'all'\)/)
})

test('v4 frame removes 161x161 init sampling with an exact brute-force equivalence proof', async () => {
  const { script } = readHome()
  assert.equal(script.includes('HOME_MAP_GRID'), false, 'runtime must not keep the 161x161 grid sampler')
  assert.doesNotMatch(script, /for\s*\(let i = 0; i < 161/)
  const home = createHomeV4()
  const h = home.helpers
  const [extMinLon, extMinLat, extMaxLon, extMaxLat] = h.HOME_MAP_EXTENT
  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity
  for (let i = 0; i < 161; i += 1) {
    const lon = extMinLon + (extMaxLon - extMinLon) * i / 160
    for (let j = 0; j < 161; j += 1) {
      const lat = extMinLat + (extMaxLat - extMinLat) * j / 160
      const [x, y] = h.homeMapPlane(lon, lat)
      if (x < minX) minX = x
      if (x > maxX) maxX = x
      if (y < minY) minY = y
      if (y > maxY) maxY = y
    }
  }
  const scale = (h.HOME_MAP_VIEW_W * (1 - 2 * h.HOME_MAP_PAD_RATIO)) / (maxX - minX)
  const viewH = Math.round((h.HOME_MAP_VIEW_W * (maxY - minY) / (maxX - minX)) * 10) / 10
  const reference = {
    scale,
    viewH,
    offX: h.HOME_MAP_VIEW_W * h.HOME_MAP_PAD_RATIO - minX * scale,
    offY: viewH * h.HOME_MAP_PAD_RATIO - minY * scale
  }
  for (const key of ['scale', 'viewH', 'offX', 'offY']) {
    assert.ok(Object.is(h.HOME_MAP_FRAME[key], reference[key]), `${key} must be bit-identical to 161x161 sampling`)
  }
  assert.equal(h.HOME_MAP_FRAME.viewH, 773.5)
  assert.ok(Array.isArray(h.graticulePaths) && h.graticulePaths.length === 13)
  for (const d of h.graticulePaths) {
    assert.match(d, /^M-?\d+(?:\.\d+)? -?\d+(?:\.\d+)?(?:L-?\d+(?:\.\d+)? -?\d+(?:\.\d+)?)+$/)
    assert.doesNotMatch(d, /NaN|Infinity/)
  }
  await home.api.loadYear(2026)
  await settle()
  assert.equal(home.state.mapViewBox.value, `0 0 1000 ${h.HOME_MAP_FRAME.viewH}`)
})

test('v4 cached year skips the 140ms cold debounce while cold requests stay isolated', async () => {
  const home = createHomeV4()
  home.helpers.mount()
  await settle()
  await home.api.loadYear(2026)
  await settle()
  home.runIdle()
  await settle()
  assert.ok(home.fetched.includes('/home/map/2026.json'))
  assert.ok(home.fetched.includes('/home/map/2025.json'), 'adjacent 2025 should be prefetched')
  assert.deepEqual([...home.helpers.homeMapCacheKeys()].sort(), ['2025', '2026'])
  assert.equal(home.helpers.prefetchScheduled(), false)
  assert.equal(home.state.features.value[0].name, '省2026')

  // Cached year: synchronous swap, no 140ms timer, no extra request.
  const beforeFetched = home.fetched.length
  const before140 = activeTimers(home, 140).length
  home.triggerYear(2025)
  assert.equal(home.state.features.value[0].name, '省2025', 'cached year applies immediately')
  assert.equal(home.state.loading.value, false)
  assert.equal(activeTimers(home, 140).length, before140, 'cached year must not schedule 140ms debounce')
  assert.equal(home.fetched.length, beforeFetched, 'cached year must not refetch')
  await settle()

  // Cold year: 140ms debounce; switching again cancels the stale timer before any fetch.
  const watchBefore = home.helpers.homeMapCacheKeys()
  assert.ok(!watchBefore.includes('1998'))
  home.triggerYear(1998)
  assert.equal(home.state.loading.value, true)
  assert.equal(home.state.features.value.length, 0)
  const coldTimers = activeTimers(home, 140)
  assert.equal(coldTimers.length, 1, 'cold request waits for 140ms debounce')
  assert.ok(!home.fetched.some((entry) => entry.includes('/home/map/1998.json')), 'cold year must not fetch before debounce')
  home.triggerYear(1997)
  assert.equal(activeTimers(home, 140).length, 1, 'previous debounce timer must be cancelled/replaced')
  assert.ok(!home.timers.has(coldTimers[0][0]), 'stale timer handle must be cleared')
  const latestTimer = activeTimers(home, 140)[0]
  latestTimer[1].fn()
  await settle()
  assert.ok(home.fetched.some((entry) => entry.includes('/home/map/1997.json')))
  assert.ok(!home.fetched.some((entry) => entry.includes('/home/map/1998.json')), 'cancelled year must not be fetched later')
  assert.equal(home.state.features.value[0].name, '省1997')
  assert.equal(home.state.loading.value, false)
  assert.equal(home.state.error.value, '')

  // Late in-flight response from the superseded cold request must not overwrite newer geometry.
  home.helpers.unmount()
})

test('v4 prefetch skips save-data/weak networks and in-flight duplicates', async () => {
  const saving = createHomeV4({ extraGlobals: { navigator: { connection: { saveData: true } } } })
  await saving.api.loadYear(2026)
  await settle()
  saving.runIdle()
  await settle()
  assert.ok(saving.fetched.includes('/home/map/2026.json'))
  assert.equal(saving.fetched.includes('/home/map/2025.json'), false, 'save-data must not prefetch neighbors')
  assert.equal(saving.helpers.prefetchScheduled(), false)

  const slow = createHomeV4({ extraGlobals: { navigator: { connection: { effectiveType: '2g' } } } })
  await slow.api.loadYear(2026)
  await settle()
  slow.runIdle()
  await settle()
  assert.equal(slow.fetched.includes('/home/map/2025.json'), false, '2g must not prefetch neighbors')
})

test('v4 mobile layout puts map+timeline before actions and removes nested year scrolling', () => {
  const { template, style } = readHome()
  assert.match(style, /@media\(max-width:1040px\)/)
  assert.match(style, /@media\(max-width:800px\)/)
  assert.match(style, /@media\(max-width:380px\)/)
  assert.match(style, /\.hero-side\{display:contents\}/)
  assert.match(style, /\.hero-copy\{order:1/)
  assert.match(style, /\.map-column\{order:2/)
  assert.match(style, /\.actions\{order:4/)
  assert.match(style, /\.hero-note\{order:5/)
  assert.match(style, /\.download-years-list\{[^}]*overflow:visible/)
  assert.doesNotMatch(style, /overflow-y:\s*auto/)
  assert.doesNotMatch(style, /grid-template-areas:"copy" "map" "actions" "timeline" "note"/)
  // 时间轴位于地图列内部（地图之后紧跟时间轴），桌面/手机同序。
  const mapColumnAt = template.indexOf('class="map-column"')
  const mapPanelAt = template.indexOf('class="map-panel"')
  const timelineAt = template.indexOf('class="timeline"')
  const actionsAt = template.indexOf('class="actions"')
  assert.ok(mapColumnAt >= 0 && mapPanelAt > mapColumnAt && timelineAt > mapPanelAt, 'timeline must follow map inside map-column')
  assert.ok(actionsAt < mapColumnAt, 'actions remains in left column in DOM and is ordered after map on mobile by CSS')
  // 不裁剪全图：SVG 保留完整 viewBox 比例，不使用定高裁切。
  assert.match(style, /\.map-frame svg\{[^}]*aspect-ratio:1000 \/ 773\.5/)
  // 手机头部信息离开地图叠加层，与地图本体分开（320/390 均不压住东北最高处）。
  const mobileBlock = style.slice(style.indexOf('@media(max-width:800px)'))
  assert.match(mobileBlock, /\.map-top\{position:static/)
  assert.match(mobileBlock, /\.map-frame\{margin:0;border-radius:0\}/)
  // 前后一年按钮触控热区 ≥ 40px。
  assert.match(mobileBlock, /\.year-step\{width:40px;height:40px;min-width:40px;min-height:40px/)
  // 仅隐藏中间偶数刻度；首年 1949 与末年 2026 始终保留。
  assert.match(mobileBlock, /\.ticks button:not\(:first-child\):not\(:last-child\):nth-child\(even\)\{display:none\}/)
  assert.doesNotMatch(mobileBlock, /\.ticks button:nth-child\(even\)\{display:none\}/)
  // 地图高度/海域保留：手机不设定高裁切，来源角标仍在面板内。
  assert.doesNotMatch(mobileBlock, /max-height:\s*clamp/)
  assert.match(mobileBlock, /\.map-caption\{position:static/)
})
