/*
 * Performance candidate regression fixtures (synthetic only; no network/browser/D samples).
 * Covers: combined root meta+counts request, session request coalescing, early Atlas geometry.
 * Run: node --test qa/test_perf_candidate_requests.mjs
 */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import * as atlasApi from '../src/atlas/api.js'
import * as cluesApi from '../src/clues/api.js'
import { listPublicClues, submitPublicMessage, submitClue } from '../src/clues/api.js'
import { fetchSession as fetchReviewSession } from '../src/review/api.js'
import { SESSION_FETCH_INTERNALS, fetchSessionText } from '../src/shared/sessionFetch.js'

function resetAtlasRoot() {
  // setNativeRootVersion clears meta/count caches/epoch whenever the binding changes.
  atlasApi.setNativeRootVersion(`reset-${Math.random().toString(16).slice(2)}`)
  atlasApi.setNativeRootVersion('')
}

async function waitFor(predicate, label) {
  for (let i = 0; i < 100; i += 1) {
    if (predicate()) return
    await new Promise((resolve) => setTimeout(resolve, 2))
  }
  throw new Error(`timed out waiting for ${label}`)
}

const ROOT = 'a'.repeat(64)
const FULL_META = {
  ok: true,
  rootVersion: ROOT,
  scope: 'native-full',
  fullCoverage: true,
  partial: false,
  previewOnly: false,
  coverage: null,
  overlay: null,
}
const SCOPED_META_WITH_COUNTS = {
  ...FULL_META,
  levelCounts: { year: 2026, province: 34, prefecture: 345, county: 2854, total: 3233 },
  catalogueOnly: { province: 0, prefecture: 0, county: 0, total: 0 },
  scope000000: { province: 0, prefecture: 0, county: 1, total: 1 },
}

test('perf candidate: combined scoped meta+counts request serves root contract and avoids duplicate meta', async () => {
  resetAtlasRoot()
  const previousFetch = globalThis.fetch
  const calls = []
  globalThis.fetch = async (url, init = {}) => {
    const u = new URL(typeof url === 'string' ? url : url.url, 'http://localhost')
    calls.push({ path: u.pathname, query: u.search, method: init.method || 'GET' })
    if (u.pathname === '/api/native-features-meta' && u.searchParams.get('level')) {
      return new Response(JSON.stringify(SCOPED_META_WITH_COUNTS), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      })
    }
    throw new Error(`unexpected fetch ${u.pathname}${u.search}`)
  }
  try {
    const loaded = await atlasApi.prepareNativeMetaAndCounts(2026)
    assert.equal(loaded.meta.rootVersion, ROOT)
    assert.equal(loaded.counts.year, 2026)
    assert.equal(loaded.counts.province, 34)
    assert.equal(loaded.counts.county, 2854)
    assert.equal(calls.length, 1)
    assert.deepEqual(calls[0], {
      path: '/api/native-features-meta',
      query: '?year=2026&level=province',
      method: 'GET',
    })

    // Follow-up legacy callers and counts reuse the committed root+counts snapshot.
    const meta = await atlasApi.prepareNativeFeatures()
    const counts = await atlasApi.fetchNativeLevelCounts(2026)
    assert.equal(meta.rootVersion, ROOT)
    assert.equal(meta.fullCoverage, true)
    assert.equal(counts.rootVersion, ROOT)
    assert.equal(counts.province, 34)
    assert.equal(calls.length, 1, 'no second unscoped or scoped meta request')
  } finally {
    globalThis.fetch = previousFetch
    resetAtlasRoot()
  }
})

test('perf candidate: unbound fetchNativeLevelCounts uses one scoped meta request', async () => {
  resetAtlasRoot()
  const previousFetch = globalThis.fetch
  const calls = []
  globalThis.fetch = async (url, init = {}) => {
    const u = new URL(typeof url === 'string' ? url : url.url, 'http://localhost')
    calls.push({ path: u.pathname, query: u.search })
    if (u.pathname === '/api/native-features-meta' && u.searchParams.get('level')) {
      return new Response(JSON.stringify(SCOPED_META_WITH_COUNTS), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      })
    }
    throw new Error(`unexpected fetch ${u.pathname}${u.search}`)
  }
  try {
    const counts = await atlasApi.fetchNativeLevelCounts(2026)
    assert.equal(counts.year, 2026)
    assert.equal(counts.rootVersion, ROOT)
    assert.equal(calls.length, 1)
    assert.equal(calls[0].query, '?year=2026&level=province')
    const meta = await atlasApi.prepareNativeFeatures()
    assert.equal(meta.rootVersion, ROOT)
    assert.equal(calls.length, 1, 'root meta cache populated from scoped response')
  } finally {
    globalThis.fetch = previousFetch
    resetAtlasRoot()
  }
})

test('perf candidate: anonymous session reads coalesce; guestboard never issues a session request', async () => {
  SESSION_FETCH_INTERNALS.reset()
  const previousFetch = globalThis.fetch
  const sessionCalls = []
  const guestCalls = []
  let release = null
  globalThis.fetch = async (url, init = {}) => {
    const target = String(url)
    if (target.startsWith('/api/clues')) {
      if (init.credentials !== 'omit') throw new Error(`guestboard must not carry a session: ${target}`)
      guestCalls.push({ url: target, init })
      return new Response(JSON.stringify({ items: [], nextOffset: null }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      })
    }
    sessionCalls.push({ url: target, init })
    await new Promise((resolve) => { release = resolve })
    return new Response(JSON.stringify({ items: [], nextOffset: null }), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    })
  }
  try {
    const firstRead = fetchSessionText('/api/session')
    const secondRead = fetchSessionText('/api/session')
    await waitFor(() => typeof release === 'function', 'session fetch started')
    assert.equal(sessionCalls.length, 1, 'concurrent anonymous readers share one in-flight request')
    release()
    const [a, b] = await Promise.all([firstRead, secondRead])
    assert.equal(a.status, 200)
    assert.equal(b.status, 200)
    assert.equal(sessionCalls.length, 1)
    // Short TTL coalesces a follow-up seed within the same page.
    await fetchSessionText('/api/session')
    assert.equal(sessionCalls.length, 1, 'TTL keeps the single request')

    // Guestboard: the clues API exposes no session probe and every call is session-free.
    assert.equal(typeof cluesApi.fetchAuthSession, 'undefined', 'clues API must not expose a session probe')
    assert.deepEqual(Object.keys(cluesApi).sort(), [
      'ClueApiError', 'listPublicClues', 'submitClue', 'submitPublicMessage'
    ])
    const guestList = await listPublicClues({ limit: 20, offset: 0 })
    assert.deepEqual(guestList, { items: [], nextOffset: null })
    await submitPublicMessage({ username: '访客', email: 'guest@example.invalid', body: '正文' })
      .then((posted) => assert.equal(posted.sourceKey, undefined))
      .catch((error) => assert.equal(error.kind, 'invalid'))
    await submitClue({
      fields: { description: '内容' },
      contact: { username: '访客', email: 'guest@example.invalid' }
    }).then((posted) => assert.equal(posted.id, undefined))
      .catch((error) => assert.equal(error.kind, 'invalid'))
    assert.equal(guestCalls.length, 3, 'three guest calls hit /api/clues endpoints only')
    assert.equal(sessionCalls.length, 1, 'guestboard never adds a session request')
  } finally {
    globalThis.fetch = previousFetch
    SESSION_FETCH_INTERNALS.reset()
  }
})

test('perf candidate: review /api/session callers share one request and custom fetchImpl stays isolated', async () => {
  SESSION_FETCH_INTERNALS.reset()
  const previousFetch = globalThis.fetch
  let calls = 0
  globalThis.fetch = async (url, init = {}) => {
    calls += 1
    assert.equal(url, '/api/session')
    assert.equal(init.credentials, 'same-origin')
    return new Response(JSON.stringify({ authenticated: true, role: 'reviewer' }), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    })
  }
  try {
    const [first, second] = await Promise.all([
      fetchReviewSession({ hostname: 'example.test' }),
      fetchReviewSession({ hostname: 'example.test' }),
    ])
    assert.equal(calls, 1)
    assert.equal(first.mode, 'cloud')
    assert.equal(first.authenticated, true)
    assert.equal(first.role, 'reviewer')
    assert.deepEqual(second, first)

    const local = await fetchReviewSession({ hostname: '127.0.0.1' })
    assert.equal(local.mode, 'local')
    assert.equal(calls, 1, 'loopback keeps local mode without /api/session')

    const customCalls = []
    const customFetch = async (url) => {
      customCalls.push(url)
      return new Response('{"ok":true}', { status: 200 })
    }
    await fetchSessionText('/api/session', { fetchImpl: customFetch })
    await fetchSessionText('/api/session', { fetchImpl: customFetch })
    assert.equal(customCalls.length, 2, 'injected fetchImpl bypasses shared coalescing')
  } finally {
    globalThis.fetch = previousFetch
    SESSION_FETCH_INTERNALS.reset()
  }
})

test('perf candidate: non-OK session responses stay coalesced concurrently but do not suppress retry', async () => {
  SESSION_FETCH_INTERNALS.reset()
  const previousFetch = globalThis.fetch
  let calls = 0
  globalThis.fetch = async () => {
    calls += 1
    if (calls === 1) {
      return new Response(JSON.stringify({ error: 'temporary' }), {
        status: 503,
        headers: { 'Content-Type': 'application/json' },
      })
    }
    return new Response(JSON.stringify({ authenticated: true, role: 'reviewer' }), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    })
  }
  try {
    const first = await fetchReviewSession({ hostname: 'example.test' })
    assert.equal(first.mode, 'error')
    assert.equal(calls, 1)
    const retry = await fetchReviewSession({ hostname: 'example.test' })
    assert.equal(retry.mode, 'cloud')
    assert.equal(retry.role, 'reviewer')
    assert.equal(calls, 2, '503 response is not cached across retry')
  } finally {
    globalThis.fetch = previousFetch
    SESSION_FETCH_INTERNALS.reset()
  }
})

test('perf candidate: App carries no account/private probe; Home and Atlas still emit first-geometry', () => {
  const app = fs.readFileSync(new URL('../src/App.vue', import.meta.url), 'utf8')
  // 无登录探测后不需要为首个几何做空等待：App 不再挂 first-geometry 监听、不再排程审阅探测。
  assert.doesNotMatch(app, /ctamap:first-geometry/)
  assert.doesNotMatch(app, /scheduleReviewSessionProbe|scheduleIdle|reviewProbe/)
  assert.doesNotMatch(app, /\/api\/auth\/session|\/api\/session/)
  assert.doesNotMatch(app, /AccountControl|loadAuthSession|loginHref|reviewLinkHref|data-reviewer-nav/)
  assert.doesNotMatch(app, /accounts\//)
  // 首页与地图仍各自发射首个几何事件，供其自身流程使用。
  const home = fs.readFileSync(new URL('../src/views/Home.vue', import.meta.url), 'utf8')
  assert.match(home, /ctamap:first-geometry/)
  const atlas = fs.readFileSync(new URL('../src/views/Atlas.vue', import.meta.url), 'utf8')
  assert.match(atlas, /ctamap:first-geometry/)
  // 匿名请求去重、键盘与无障碍约束继续由共享层与实际组件承载。
  assert.doesNotMatch(app, /previousFetch/)
  assert.match(app, /function onDocumentKey/)
  assert.match(app, /closeMenu\(\{ restoreFocus: true \}\)/)
  assert.match(app, /aria-current/)
})
