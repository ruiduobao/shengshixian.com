/*
 * Lightweight regressions for the legacy-a11y/sessionFetch port on 0eb7906.
 * Synthetic fetch stubs only: no browser, network, build, or private data.
 * Run: node --test qa/test_legacy_a11y_identity_regression.mjs
 */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import * as atlasApi from '../src/atlas/api.js'
import * as cluesApi from '../src/clues/api.js'
import { fetchSession as fetchReviewSession } from '../src/review/api.js'
import {
  SESSION_FETCH_INTERNALS,
  clearSessionFetchCache,
  fetchSessionText
} from '../src/shared/sessionFetch.js'

const read = (name) => fs.readFileSync(new URL(`../src/${name}`, import.meta.url), 'utf8')

function resetAtlasRoot() {
  atlasApi.setNativeRootVersion(`reset-${Math.random().toString(16).slice(2)}`)
  atlasApi.setNativeRootVersion('')
}

async function waitFor(predicate, label) {
  for (let i = 0; i < 200; i += 1) {
    if (predicate()) return
    await new Promise((resolve) => setTimeout(resolve, 2))
  }
  throw new Error(`timed out waiting for ${label}`)
}

const ROOT_A = 'a'.repeat(64)
const ROOT_B = 'b'.repeat(64)

test('anonymous session cache: clearing prevents old in-flight/cached payload reuse', async () => {
  SESSION_FETCH_INTERNALS.reset()
  const previousFetch = globalThis.fetch
  let calls = 0
  let releaseFirst = null
  let generation = 'A'
  globalThis.fetch = async () => {
    calls += 1
    if (generation === 'A' && calls === 1) {
      await new Promise((resolve) => { releaseFirst = resolve })
    }
    return new Response(JSON.stringify({ generation }), {
      status: 200,
      headers: { 'Content-Type': 'application/json' }
    })
  }
  try {
    // 无登录态：这里只验证匿名文本请求的短时合并与代次失效语义。
    const inFlightA = fetchSessionText('/api/session')
    await waitFor(() => typeof releaseFirst === 'function', 'first anonymous request')
    // 清空合并层时，旧代次在途请求必须被中止，不得把旧响应交给新调用方。
    clearSessionFetchCache()
    releaseFirst()
    await assert.rejects(inFlightA, (error) => error?.name === 'AbortError')
    generation = 'B'
    const freshB = await fetchSessionText('/api/session')
    assert.equal(freshB.text, '{"generation":"B"}')
    assert.equal(calls, 2, 'old-generation task must not be reused after cache clear')

    // 短 TTL 合并同代次的重复读取；清空后不得再返回上一代次缓存。
    const coalesced = await fetchSessionText('/api/session')
    assert.equal(coalesced.text, '{"generation":"B"}')
    assert.equal(calls, 2, 'short TTL coalesces same-generation reads')
    clearSessionFetchCache()
    generation = 'C'
    const freshC = await fetchSessionText('/api/session')
    assert.equal(freshC.text, '{"generation":"C"}')
    assert.equal(calls, 3, 'cleared cache must not serve the previous generation response')

    // 显式 force 同样绕过缓存。
    const forced = await fetchSessionText('/api/session', { force: true })
    assert.equal(forced.text, '{"generation":"C"}')
    assert.equal(calls, 4)
  } finally {
    globalThis.fetch = previousFetch
    SESSION_FETCH_INTERNALS.reset()
  }
})

test('guestboard: clues API exposes no account probe and every call is session-free', async () => {
  SESSION_FETCH_INTERNALS.reset()
  const previousFetch = globalThis.fetch
  let sessionCalls = 0
  globalThis.fetch = async (url, init = {}) => {
    if (String(url).includes('/api/auth/session')) {
      sessionCalls += 1
      return new Response('{"user":null}', { status: 200 })
    }
    if (init.credentials !== 'omit') {
      throw new Error(`guestboard request must not carry a session: ${url}`)
    }
    return new Response('{"items":[],"nextOffset":null}', {
      status: 200,
      headers: { 'Content-Type': 'application/json' }
    })
  }
  try {
    const exported = Object.keys(cluesApi).sort()
    assert.deepEqual(exported, ['ClueApiError', 'listPublicClues', 'submitClue', 'submitPublicMessage'])
    assert.equal('fetchAuthSession' in cluesApi, false, 'no legacy session probe may remain')
    const list = await cluesApi.listPublicClues({ limit: 20, offset: 0 })
    assert.deepEqual(list, { items: [], nextOffset: null })
    assert.equal(sessionCalls, 0, 'guestboard never probes /api/auth/session')
  } finally {
    globalThis.fetch = previousFetch
    SESSION_FETCH_INTERNALS.reset()
  }
})

test('sessionFetch abort isolation and injected fetchImpl bypass', async () => {
  SESSION_FETCH_INTERNALS.reset()
  const previousFetch = globalThis.fetch
  let release = null
  let calls = 0
  globalThis.fetch = async () => {
    calls += 1
    await new Promise((resolve) => { release = resolve })
    return new Response('{"ok":true}', { status: 200 })
  }
  try {
    const controller = new AbortController()
    const first = fetchSessionText('/api/session', { signal: controller.signal })
    const second = fetchSessionText('/api/session')
    await waitFor(() => typeof release === 'function', 'shared fetch started')
    controller.abort()
    await assert.rejects(first, (error) => error?.name === 'AbortError')
    release()
    const raw = await second
    assert.equal(raw.status, 200)
    assert.equal(calls, 1, 'one subscriber abort must not abort the shared request for others')

    let customCalls = 0
    const custom = async () => {
      customCalls += 1
      return new Response('{"custom":true}', { status: 200 })
    }
    await fetchSessionText('/api/session', { fetchImpl: custom })
    await fetchSessionText('/api/session', { fetchImpl: custom })
    assert.equal(customCalls, 2, 'custom fetchImpl bypasses shared cache')
  } finally {
    globalThis.fetch = previousFetch
    SESSION_FETCH_INTERNALS.reset()
  }
})

test('review session keeps loopback local mode and does not fetch /api/session', async () => {
  SESSION_FETCH_INTERNALS.reset()
  const previousFetch = globalThis.fetch
  let calls = 0
  globalThis.fetch = async () => {
    calls += 1
    return new Response('{"authenticated":true,"role":"reviewer"}', { status: 200 })
  }
  try {
    const local = await fetchReviewSession({ hostname: '127.0.0.1' })
    assert.equal(local.mode, 'local')
    assert.equal(calls, 0)
    const cloud = await fetchReviewSession({ hostname: 'example.test' })
    assert.equal(cloud.mode, 'cloud')
    assert.equal(cloud.role, 'reviewer')
    assert.equal(calls, 1)
  } finally {
    globalThis.fetch = previousFetch
    SESSION_FETCH_INTERNALS.reset()
  }
})

test('combined scoped meta+counts tolerates invalid counts without weakening root contract', async () => {
  resetAtlasRoot()
  const previousFetch = globalThis.fetch
  const calls = []
  let scopedCount = 0
  globalThis.fetch = async (url) => {
    const parsed = new URL(typeof url === 'string' ? url : url.url, 'http://localhost')
    calls.push(parsed.pathname + parsed.search)
    if (parsed.pathname === '/api/native-features-meta') {
      if (parsed.searchParams.get('level')) {
        scopedCount += 1
        const levelCounts = scopedCount === 1
          ? { year: 2026, province: 34, prefecture: 345, county: 'bad', total: 379 }
          : { year: 2026, province: 34, prefecture: 345, county: 2854, total: 3233 }
        return new Response(JSON.stringify({
          ok: true,
          rootVersion: ROOT_A,
          scope: 'native-full',
          fullCoverage: true,
          partial: false,
          previewOnly: false,
          coverage: null,
          overlay: null,
          levelCounts
        }), { status: 200, headers: { 'Content-Type': 'application/json' } })
      }
      return new Response(JSON.stringify({
        ok: true,
        rootVersion: ROOT_A,
        scope: 'native-full',
        fullCoverage: true,
        partial: false,
        previewOnly: false,
        coverage: null,
        overlay: null
      }), { status: 200, headers: { 'Content-Type': 'application/json' } })
    }
    throw new Error(`unexpected fetch ${parsed.pathname}${parsed.search}`)
  }
  try {
    const combined = await atlasApi.prepareNativeMetaAndCounts(2026)
    assert.equal(combined.meta.rootVersion, ROOT_A)
    assert.equal(combined.counts, null, 'invalid additive counts are best-effort only')
    assert.equal(calls.length, 1)
    // The validated root meta is cached even when counts were ignored.
    const meta = await atlasApi.prepareNativeFeatures()
    assert.equal(meta.rootVersion, ROOT_A)
    assert.equal(calls.length, 1)
    const counts = await atlasApi.fetchNativeLevelCounts(2026)
    assert.equal(counts.rootVersion, ROOT_A)
    assert.equal(counts.county, 2854)
    assert.equal(calls.length, 2, 'counts-only scoped retry after invalid additive block')
  } finally {
    globalThis.fetch = previousFetch
    resetAtlasRoot()
  }
})

test('root switch isolates combined meta+counts cache', async () => {
  resetAtlasRoot()
  const previousFetch = globalThis.fetch
  let root = ROOT_A
  let calls = 0
  globalThis.fetch = async () => {
    calls += 1
    return new Response(JSON.stringify({
      ok: true,
      rootVersion: root,
      scope: 'native-full',
      fullCoverage: true,
      partial: false,
      previewOnly: false,
      coverage: null,
      overlay: null,
      levelCounts: { year: 2026, province: 34, prefecture: 345, county: 2854, total: 3233 }
    }), { status: 200, headers: { 'Content-Type': 'application/json' } })
  }
  try {
    const first = await atlasApi.prepareNativeMetaAndCounts(2026)
    assert.equal(first.meta.rootVersion, ROOT_A)
    root = ROOT_B
    atlasApi.setNativeRootVersion(ROOT_B)
    const second = await atlasApi.prepareNativeMetaAndCounts(2026)
    assert.equal(second.meta.rootVersion, ROOT_B)
    assert.equal(second.counts.rootVersion, ROOT_B)
    assert.equal(calls, 2, 'new root must not reuse old root counts')
  } finally {
    globalThis.fetch = previousFetch
    resetAtlasRoot()
  }
})

test('static wiring: no account probe, boot coalescing, accessibility and drill/keyboard protection', () => {
  // 账号与登录相关模块已整体退役：源码中不再存在 accounts/ 目录与其 store。
  assert.equal(fs.existsSync(new URL('../src/accounts/store.js', import.meta.url)), false)
  assert.equal(fs.existsSync(new URL('../src/accounts', import.meta.url)), false)
  for (const file of ['review/api.js']) {
    const source = read(file)
    assert.match(source, /from '\.\.\/shared\/sessionFetch\.js'|from '\.\.\/\.\.\/shared\/sessionFetch\.js'/, `${file} imports sessionFetch`)
    assert.match(source, /fetchSessionText\(/, `${file} uses coalesced session fetch`)
  }
  // Guestboard: no account/session wiring at all; real capabilities (public read,
  // guest JSON message, guest multipart clue) remain and never attach a session.
  const cluesApiSource = read('clues/api.js')
  assert.doesNotMatch(cluesApiSource, /sessionFetch|fetchSessionText|auth\/session|accounts\//)
  assert.match(cluesApiSource, /export async function listPublicClues/)
  assert.match(cluesApiSource, /export async function submitPublicMessage/)
  assert.match(cluesApiSource, /export async function submitClue/)
  assert.equal((cluesApiSource.match(/credentials: 'omit'/g) || []).length, 3)
  assert.doesNotMatch(cluesApiSource, /credentials: 'same-origin'/)
  const cluesView = read('views/Clues.vue')
  assert.doesNotMatch(cluesView, /auth\/session|fetchAuthSession|loginHref|login-gate|我的提交|accounts\//)
  assert.match(cluesView, /GuestContact/)
  assert.match(cluesView, /PublicClueThread/)
  assert.match(cluesView, /submitPublicMessage/)
  assert.match(cluesView, /submitClue/)

  const home = read('views/Home.vue')
  assert.match(home, /ctamap:first-geometry/)
  const app = read('App.vue')
  // App 不再监听首几何做登录探测空等，也不再挂账号控件或审阅导航。
  assert.doesNotMatch(app, /ctamap:first-geometry|scheduleIdle|reviewProbe|reviewLinkHref|AccountControl|loadAuthSession/)
  assert.doesNotMatch(app, /\/api\/auth\/session|\/api\/session|accounts\//)
  // 导航键盘/焦点与无障碍约束保留。
  assert.match(app, /function onDocumentKey/)
  assert.match(app, /closeMenu\(\{ restoreFocus: true \}\)/)
  assert.match(app, /aria-current/)
  const atlas = read('views/Atlas.vue')
  assert.match(atlas, /prepareNativeMetaAndCounts/)
  assert.match(atlas, /const earlyFeatures = needsCatalogForFeatures \? null : loadFeatures/)
  assert.match(atlas, /notifyAuxReady\(y\)/)
  assert.match(atlas, /scheduleDeferredReviews\(y\)/)
  assert.match(atlas, /if \(showRevisions\.value\) requests\.push\(fetchReviews/)
  assert.match(atlas, /async function loadReviews[\s\S]*?unmounted/)
  const compare = read('views/Compare.vue')
  assert.match(compare, /const uniqueYears = \[\.\.\.new Set\(years\.map\(\(value\) => Number\(value\)\)\)\]/)
  // Existing drill-down and click semantics stay intact.
  assert.match(read('atlas/MapCanvas.vue'), /onPathDblClick[\s\S]*?emit\('drill', id\)/)
  assert.match(read('atlas/MapCanvas.vue'), /@click\.stop="onPathClick\(item\.id, \$event\)"/)
  assert.match(compare, /@click\.stop="selectFeature\(shape\.feature, index\)"/)
  assert.match(compare, /function splitKey\(event\)/)
  // Editor keyboard/form alternative and existing toolbar shortcuts.
  const editor = read('editor/TopologyEditor.vue')
  assert.match(editor, /import TopologyAccessibilityPanel/)
  assert.match(editor, /@a11y-model="a11yModel = \$event"/)
  assert.match(editor, /<TopologyAccessibilityPanel/)
  assert.match(editor, /function handleKeydown\(event\)/)
  assert.match(editor, /function operate\(op\)/)
  const panel = read('editor/TopologyAccessibilityPanel.vue')
  assert.match(panel, /handleVertexKeydown/)
  assert.match(panel, /handlePercentKeydown/)
  assert.match(panel, /handleLinePointKeydown/)
  assert.match(panel, /@select="|\$emit\('select'|emit\('select'/)
  const canvas = read('editor/TopologyCanvas.vue')
  assert.match(canvas, /'a11y-model'/)
  assert.match(canvas, /@pointerdown="start\(\$event\)"/)
})
