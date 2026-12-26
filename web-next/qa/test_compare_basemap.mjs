/*
 * Compare 遥感底图入口/图层切换离线回归（不联网、无浏览器）。
 * 覆盖：
 * - 首屏不加载底图模块，启用后才动态加载 AtlasBasemap + 既有 atlasSatelliteSources；
 * - 图源列表完全来自既有工厂（不新增外部服务），可切换/不透明度/归属/错误状态；
 * - basemapView 与 Compare SVG xMidYMid meet 可见范围严格一致；
 * - 离线/在线监听注册与卸载清理、旧图源错误忽略；
 * - 控件不触发地图平移缩放、模板无障碍与样式边界。
 */
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import { atlasSatelliteSources } from '../src/editor/satelliteSources.js'

const SOURCE_PATH = new URL('../src/views/Compare.vue', import.meta.url)
const source = fs.readFileSync(SOURCE_PATH, 'utf8')
const scriptMatch = source.match(/<script setup>([\s\S]*?)<\/script>/)
assert.ok(scriptMatch, 'Compare.vue missing script setup')
let script = scriptMatch[1].replace(/^import[\s\S]*?from\s+['"][^'"]+['"];?[ \t]*$/gm, '')
script = script.replace("import('../atlas/AtlasBasemap.vue')", '__loadBasemapComponent()')
script = script.replace("import('../editor/satelliteSources.js')", '__loadBasemapSources()')

function createCompare() {
  const loc = {
    search: '?year=2019&to=2019&province=370000&level=prefecture',
    href: 'http://localhost/compare/?year=2019&to=2019&province=370000&level=prefecture'
  }
  const listeners = new Map()
  const removedListeners = []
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
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set())
      listeners.get(type).add(fn)
    },
    removeEventListener(type, fn) {
      listeners.get(type)?.delete(fn)
      removedListeners.push([type, fn])
    },
    dispatchEvent() { return true }
  }
  const watchers = []
  const lifecycle = { mounted: [], unmounted: [] }
  const loads = { component: 0, sources: 0 }
  const mocks = {
    computed: (fn) => ({ get value() { return fn() } }),
    ref: (value) => ({ value }),
    shallowRef: (value) => ({ value }),
    watch: (sources, cb, opts) => { watchers.push({ sources, cb, opts }); return () => {} },
    onMounted: (fn) => lifecycle.mounted.push(fn),
    onBeforeUnmount: (fn) => lifecycle.unmounted.push(fn),
    atlasApi: {},
    project: (lon, lat) => Array.isArray(lon) ? [Number(lon[0]), Number(lon[1])] : [Number(lon), Number(lat)],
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
    loadYearOptions: async () => ({ ok: true, options: [2019] }),
    mergeYearOptions: (list, preserved) => [...new Set([...(list || []), ...(preserved || [])].filter(Number.isInteger))].sort((a, b) => a - b),
    preservedYearOptions: (a, b) => [a, b].filter(Number.isInteger),
    rememberSuccessfulYear: () => {},
    validYearValue: (value) => {
      if (value === null || value === undefined || value === '') return null
      const n = Number(value)
      return Number.isInteger(n) && n >= 1949 && n <= 2026 ? n : null
    },
    yearAvailabilityErrorText: (_error, fallback) => fallback || '年份列表暂不可用',
    __loadBasemapComponent: async () => {
      loads.component += 1
      return { default: { name: 'AtlasBasemapStub' } }
    },
    __loadBasemapSources: async () => {
      loads.sources += 1
      return { atlasSatelliteSources }
    }
  }
  const factory = new Function(...Object.keys(mocks), `${script}
return {
  view, mapSize, basemapOpen, basemapEnabled, basemapSourceId, basemapOpacity,
  basemapError, basemapSources, basemapComponent, basemapLoading, basemapLoadError,
  basemapSource, basemapActive, basemapView, loadBasemapModules, onBasemapError,
  onWindowOffline, onWindowOnline
}`)
  const component = factory(...Object.values(mocks))
  return {
    ...component,
    loads,
    watchers,
    listeners,
    removedListeners,
    get hasOfflineListener() { return Boolean(listeners.get('offline')?.size) },
    get hasOnlineListener() { return Boolean(listeners.get('online')?.size) },
    mount() { for (const fn of lifecycle.mounted) fn() },
    unmount() { for (const fn of lifecycle.unmounted) fn() }
  }
}

test('Compare basemap is lazy, single-flight, and uses only existing atlasSatelliteSources', async () => {
  const c = createCompare()
  assert.equal(c.basemapEnabled.value, false)
  assert.equal(c.basemapActive.value, false)
  assert.equal(c.basemapSources.value.length, 0)
  assert.deepEqual(c.loads, { component: 0, sources: 0 }, 'basemap modules must not load before opt-in')
  const enableWatcher = c.watchers.find((item) => item.sources === c.basemapEnabled)
  assert.ok(enableWatcher, 'basemapEnabled watcher must exist')
  c.basemapEnabled.value = true
  enableWatcher.cb(true)
  await c.loadBasemapModules()
  assert.deepEqual(c.loads, { component: 1, sources: 1 })
  assert.equal(c.basemapActive.value, true)
  assert.equal(c.basemapSourceId.value, atlasSatelliteSources[0].id)
  assert.deepEqual(c.basemapSources.value.map((item) => item.id), atlasSatelliteSources.map((item) => item.id))
  const firstPromise = c.loadBasemapModules()
  const secondPromise = c.loadBasemapModules()
  assert.equal(firstPromise, secondPromise, 'repeated enable must reuse one in-flight module promise')
  assert.deepEqual(c.loads, { component: 1, sources: 1 })
})

test('Compare basemapView matches visible projected range under xMidYMid meet letterboxing', async () => {
  const c = createCompare()
  c.view.value = [0, 0, 100, 100]
  c.mapSize.value = { width: 0, height: 0 }
  assert.equal(c.basemapView.value, null)
  c.mapSize.value = { width: 200, height: 100 }
  assert.deepEqual(c.basemapView.value, {
    cx: 50, cy: 50, width: 200, height: 100, viewportWidth: 200, viewportHeight: 100
  })
  c.view.value = [10, 20, 100, 100]
  c.mapSize.value = { width: 100, height: 200 }
  assert.deepEqual(c.basemapView.value, {
    cx: 60, cy: 70, width: 100, height: 200, viewportWidth: 100, viewportHeight: 200
  })
  c.view.value = [0, 0, 0, 0]
  assert.equal(c.basemapView.value, null)
})

test('Compare basemap source switching and error states fail safely per source', async () => {
  const c = createCompare()
  c.basemapEnabled.value = true
  await c.loadBasemapModules()
  const firstId = c.basemapSource.value.id
  c.onBasemapError({ sourceId: 'stale-source', reason: 'timeout' })
  assert.equal(c.basemapError.value, '')
  c.onBasemapError({ sourceId: firstId, reason: 'timeout' })
  assert.match(c.basemapError.value, /超时/)
  c.onBasemapError({ sourceId: firstId, reason: 'error' })
  assert.match(c.basemapError.value, /失败/)
  c.onBasemapError({ sourceId: firstId, reason: 'offline' })
  assert.match(c.basemapError.value, /网络已断开/)
  const resetWatcher = c.watchers.find((item) => Array.isArray(item.sources) && item.sources.includes(c.basemapSourceId))
  assert.ok(resetWatcher, 'source/enabled watcher must exist')
  resetWatcher.cb()
  assert.equal(c.basemapError.value, '')
  c.onWindowOffline()
  assert.match(c.basemapError.value, /网络已断开/)
  c.onWindowOnline()
  assert.equal(c.basemapError.value, '')
})

test('Compare basemap registers offline/online listeners on mount and removes them on unmount', () => {
  const c = createCompare()
  assert.equal(c.hasOfflineListener, false)
  assert.equal(c.hasOnlineListener, false)
  c.mount()
  assert.equal(c.hasOfflineListener, true)
  assert.equal(c.hasOnlineListener, true)
  c.unmount()
  assert.equal(c.hasOfflineListener, false)
  assert.equal(c.hasOnlineListener, false)
  assert.ok(c.removedListeners.some(([type]) => type === 'offline'))
  assert.ok(c.removedListeners.some(([type]) => type === 'online'))
})

test('Compare basemap markup exposes accessible controls and does not add external services', () => {
  for (const needle of [
    'data-testid="compare-basemap-control"',
    'aria-label="底图"',
    'aria-controls="compare-basemap-panel"',
    'id="compare-basemap-panel"',
    'aria-label="启用底图"',
    'aria-label="底图图源"',
    'aria-label="底图不透明度"',
    'role="status"',
    'rel="noopener noreferrer"',
    'class="basemap-layer"',
    'preserveAspectRatio="xMidYMid meet"',
    'pointer-events="none"',
    '@pointerdown.stop',
    '@wheel.stop'
  ]) {
    assert.ok(source.includes(needle), `Compare.vue missing ${needle}`)
  }
  assert.match(source, /\.map\.has-basemap \.map-layer > path\{fill-opacity:/)

  // 不依赖 class / :class 属性先后顺序；保留 map role、aria-label/describedby 与 tabindex 断言。
  assert.match(source, /<div(?=[^>]*ref="mapElement")(?=[^>]*class="map")(?=[^>]*:class="\{ 'has-basemap': basemapActive \}")(?=[^>]*role="group")(?=[^>]*aria-label="行政区划双年对照地图[^"]*")(?=[^>]*aria-describedby="compare-map-instructions")(?=[^>]*tabindex="-1")[^>]*>/)
  const hardcodedUrls = [...source.matchAll(/https?:\/\/[^'\"\s)]+/g)].map((m) => m[0]).filter((url) => !url.startsWith('https://example.invalid'))
  assert.deepEqual(hardcodedUrls, [], 'Compare.vue must not hardcode new external services (existing https://example.invalid validator sentinel retained)')
  assert.equal(source.includes("from '../atlas/AtlasBasemap.vue'"), false, 'AtlasBasemap must stay dynamically imported')
  assert.equal(source.includes("from '../editor/satelliteSources.js'"), false, 'satelliteSources must stay dynamically imported')
  assert.equal((source.match(/import\('\.\.\/atlas\/AtlasBasemap\.vue'\)/g) || []).length, 1)
  assert.equal((source.match(/import\('\.\.\/editor\/satelliteSources\.js'\)/g) || []).length, 1)
  assert.match(source, /atlasSatelliteSources/)
  assert.equal(source.includes('createEditorSatelliteSources'), false)
})
