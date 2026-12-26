/*
 * V4 map-data fetch accelerations (synthetic only; no network/browser/D samples).
 *
 * Covers the two data-layer changes:
 *   1. immutable full-scope warm reads decode the stored body only after a 304,
 *      trust the stored byte length instead of re-encoding the whole body, and
 *      the cold write reuses the already-measured payload byte count.
 *   2. sizeOfResult stops walking once the cache byte budget is exceeded, while
 *      keeping cache accept/reject decisions unchanged.
 * Plus cancellation-race and root-isolation regressions around the deferred
 * cached-body decode.
 *
 * Run: node --test qa/test_v4_atlas_fetch.mjs
 */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  IMMUTABLE_FULLSCOPE_INTERNALS,
  requestNativeImmutable,
} from '../src/atlas/immutable-fullscope-cache.js'
import * as atlasApi from '../src/atlas/api.js'

const { buildKeyUrl, SCHEMA } = IMMUTABLE_FULLSCOPE_INTERNALS
const ROOT = 'a'.repeat(64)
const ROOT2 = 'b'.repeat(64)
const revOf = (root) => `${root}.${'c'.repeat(64)}`
const URL_ALL = 'https://www.shengshixian.com/api/native-features?year=1999&level=province&province=all'
const encoder = new TextEncoder()

function makeFeature(index, year = 1999) {
  const codes = ['110000', '120000', '130000']
  const code = codes[index % codes.length]
  return {
    type: 'Feature',
    properties: {
      featureId: `prov-${code}`,
      code,
      name: `合成省-${code}`,
      level: 'province',
      provinceCode: code,
      provinceName: `合成省-${code}`,
      year,
      kind: '省',
    },
    geometry: { type: 'Polygon', coordinates: [[[115, 39], [117, 39], [117, 41], [115, 41], [115, 39]]] },
  }
}

function streamedBody({ features, rootVersion = ROOT, pad = '' } = {}) {
  // Key order matters for the streamed prefix contract.
  const meta = {
    type: 'FeatureCollection',
    precision: 'native',
    rootVersion,
    pad,
    catalogueOnlyIds: [],
  }
  const metaText = JSON.stringify(meta).slice(0, -1)
  let text = `${metaText},"features":[\n`
  features.forEach((feature, index) => {
    text += JSON.stringify(feature)
    if (index < features.length - 1) text += ','
    text += '\n'
  })
  return `${text}]}`
}

function streamResponse(bodyText, { headers = {} } = {}) {
  const bytes = encoder.encode(bodyText)
  let offset = 0
  const stream = new ReadableStream({
    pull(controller) {
      if (offset >= bytes.length) { controller.close(); return }
      controller.enqueue(bytes.slice(offset, offset + 4096))
      offset += 4096
    },
  })
  return new Response(stream, { status: 200, headers: { 'Content-Type': 'application/json; charset=utf-8', ...headers } })
}

function createSpyCache({ mode = 'stream', chunkSize = 4096 } = {}) {
  // mode: 'stream' (body stream + text + arrayBuffer, like Cache Storage),
  //       'buffer' (arrayBuffer + text, no stream),
  //       'text'   (text only, like minimal stubs).
  const entries = new Map()
  const gate = { current: null }
  const counters = { bodyAccess: 0, bodyReads: 0, textStarted: 0, textReads: 0, bufferReads: 0, streamReads: 0, cancelled: 0 }
  async function counted(promiseFactory) {
    counters.bodyReads += 1
    if (gate.current) await gate.current
    return promiseFactory()
  }
  function makeEntry(record) {
    const bytes = encoder.encode(record.body)
    const entry = { status: 200, headers: new Headers(record.headers) }
    entry.text = async () => {
      counters.textReads += 1
      counters.textStarted += 1
      return counted(() => record.body)
    }
    if (mode !== 'text') {
      entry.arrayBuffer = async () => {
        counters.bufferReads += 1
        counters.textStarted += 1
        return counted(() => bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength))
      }
    }
    if (mode === 'stream') {
      // The body stream is created lazily on first access: a ReadableStream
      // eagerly pulls once at construction, which must not be mistaken for the
      // module reading the cached body.
      let stream = null
      Object.defineProperty(entry, 'body', {
        get() {
          counters.bodyAccess += 1
          if (stream) return stream
          let offset = 0
          stream = new ReadableStream({
            async pull(controller) {
              counters.streamReads += 1
              counters.textStarted += 1
              if (offset === 0) await counted(async () => 0)
              if (offset >= bytes.length) { controller.close(); return }
              controller.enqueue(bytes.slice(offset, offset + chunkSize))
              offset += chunkSize
            },
            cancel() { counters.cancelled += 1 },
          })
          return stream
        },
      })
    }
    return entry
  }
  const cache = {
    async match(req) {
      const url = typeof req === 'string' ? req : req.url
      const record = entries.get(url)
      if (!record) return undefined
      return makeEntry(record)
    },
    async put(req, res) {
      const url = typeof req === 'string' ? req : req.url
      const text = await res.text()
      entries.set(url, { body: text, headers: new Headers(res.headers) })
    },
    async delete(req) {
      const url = typeof req === 'string' ? req : req.url
      return entries.delete(url)
    },
    async keys() {
      return [...entries.keys()].map((url) => new Request(url, { method: 'GET' }))
    },
  }
  return { cache, entries, gate, counters, stats: () => ({ ...counters }) }
}

function setRawEntry(spy, keyUrl, body, extra = {}) {
  spy.entries.set(keyUrl, { body, headers: new Headers(extra) })
}

function withSpyCaches(spy) {
  const previous = globalThis.caches
  globalThis.caches = { open: async () => spy.cache }
  return () => { globalThis.caches = previous }
}

async function withEncodeSpy(fn) {
  const original = TextEncoder.prototype.encode
  const calls = []
  TextEncoder.prototype.encode = function patchedEncode(input) {
    // Count only UTF-8 encodes issued directly by the cache module itself;
    // Node's Response/ReadableStream internals and the test stream helper also
    // encode while running, but their immediate caller frame is not the module.
    const caller = String(new Error().stack).split('\n')[2] || ''
    if (caller.includes('immutable-fullscope-cache.js')) {
      calls.push(typeof input === 'string' ? input.length : (input && input.byteLength) || 0)
    }
    return original.call(this, input)
  }
  try {
    const value = await fn()
    return { value, calls }
  } finally {
    TextEncoder.prototype.encode = original
  }
}

const PARAMS = { year: 1999, level: 'province', province: 'all', rootVersion: ROOT, anonymous: true }

test('immutable cache: cold streamed write reuses measured bytes (no full-body re-encode) and stores exact Content-Length', async () => {
  const body = streamedBody({ features: [makeFeature(0), makeFeature(1)], pad: 'x'.repeat(24000) })
  const expectedBytes = Buffer.byteLength(body, 'utf8')
  const spy = createSpyCache()
  const restore = withSpyCaches(spy)
  try {
    const { value, calls } = await withEncodeSpy(() => requestNativeImmutable({
      url: URL_ALL,
      params: PARAMS,
      fetchImpl: async () => streamResponse(body, { headers: { 'X-CTAmap-Immutable-Revision': revOf(ROOT) } }),
      onPartial: () => {},
    }))
    assert.equal(value.features.length, 2)
    const stored = [...spy.entries.values()][0]
    assert.ok(stored)
    assert.equal(stored.body, body)
    assert.equal(stored.headers.get('Content-Length'), String(expectedBytes))
    // Before: writeCached ran byteLength(body) over the whole ~24KB body again.
    assert.equal(calls.filter((len) => len === body.length).length, 0)
  } finally {
    restore()
  }
})

test('immutable cache: buffered cold write encodes the body once for the decode budget, not twice', async () => {
  const body = JSON.stringify({
    type: 'FeatureCollection',
    precision: 'native',
    rootVersion: ROOT,
    catalogueOnlyIds: [],
    features: [makeFeature(0), makeFeature(1)],
    pad: 'x'.repeat(16000),
  })
  const expectedBytes = Buffer.byteLength(body, 'utf8')
  const spy = createSpyCache()
  const restore = withSpyCaches(spy)
  try {
    const { value, calls } = await withEncodeSpy(() => requestNativeImmutable({
      url: URL_ALL,
      params: PARAMS,
      fetchImpl: async () => new Response(body, {
        status: 200,
        headers: { 'Content-Type': 'application/json; charset=utf-8', 'X-CTAmap-Immutable-Revision': revOf(ROOT) },
      }),
    }))
    assert.equal(value.features.length, 2)
    const stored = [...spy.entries.values()][0]
    assert.equal(stored.headers.get('Content-Length'), String(expectedBytes))
    // Before: one encode for payloadBytes budget + one more in writeCached.
    assert.equal(calls.filter((len) => len === body.length).length, 1)
  } finally {
    restore()
  }
})

test('immutable cache: warm 200 never decodes the stored body; warm 304 decodes once without re-encoding', async () => {
  const spy = createSpyCache()
  const restore = withSpyCaches(spy)
  const params = { ...PARAMS }
  const rev1 = revOf(ROOT)
  const rev2 = `${ROOT}.${'d'.repeat(64)}`
  const body1 = streamedBody({ features: [makeFeature(0)] })
  const body2 = streamedBody({ features: [makeFeature(1), makeFeature(2)] })
  try {
    // Cold fill.
    await requestNativeImmutable({
      url: URL_ALL,
      params,
      fetchImpl: async () => streamResponse(body1, { headers: { 'X-CTAmap-Immutable-Revision': rev1 } }),
      onPartial: () => {},
    })
    assert.equal(spy.stats().bodyReads, 0)
    assert.equal(spy.stats().bodyAccess, 0, 'warm 200 must not even access the cached body')

    // Warm read, revision changed -> server 200 replaces the body.
    // Before: readCached decoded the old body (cached.text()) even though the
    // 200 response superseded it.
    const warmChanged = await requestNativeImmutable({
      url: URL_ALL,
      params,
      fetchImpl: async (_url, init) => {
        assert.equal(init.headers['If-None-Match'], `"${rev1}"`)
        return streamResponse(body2, { headers: { 'X-CTAmap-Immutable-Revision': rev2 } })
      },
      onPartial: () => {},
    })
    assert.equal(spy.stats().bodyReads, 0, 'warm 200 must not decode the stale cached body')
    assert.equal(warmChanged.features.length, 2)

    // Warm read, server confirms 304 -> decode the stored body exactly once,
    // and do not re-encode it to re-check the size budget.
    const { value: warm304, calls } = await withEncodeSpy(() => requestNativeImmutable({
      url: URL_ALL,
      params,
      fetchImpl: async (_url, init) => {
        assert.equal(init.headers['If-None-Match'], `"${rev2}"`)
        return new Response(null, { status: 304, headers: { ETag: `"${rev2}"` } })
      },
      onPartial: () => {},
    }))
    assert.equal(warm304.features.length, 2)
    assert.equal(spy.stats().bodyReads, 1)
    assert.equal(calls.filter((len) => len === body2.length).length, 0)
  } finally {
    restore()
  }
})

test('immutable cache: low-but-plausible Content-Length cannot pass an oversized multibyte (Chinese) cached body', async () => {
  const spy = createSpyCache({ mode: 'stream', chunkSize: 1024 })
  const restore = withSpyCaches(spy)
  const budget = 4096
  const keyUrl = buildKeyUrl({ year: 1999, level: 'province', province: 'all', rootVersion: ROOT })
  // UTF-16 length ~3.3k (under the old text-length check) but UTF-8 bytes
  // ~9.9k, i.e. far over the 4096 budget. The stored header claims 4090.
  const pad = '行政区划原始精度'.repeat(330)
  const body = JSON.stringify({
    type: 'FeatureCollection', precision: 'native', rootVersion: ROOT,
    catalogueOnlyIds: [], features: [makeFeature(0)], pad,
  })
  const actualBytes = Buffer.byteLength(body, 'utf8')
  assert.ok(body.length < budget, `setup: text length ${body.length} must look small`)
  assert.ok(actualBytes > budget * 2, `setup: real bytes ${actualBytes} must exceed budget`)
  setRawEntry(spy, keyUrl, body, {
    'X-CTAmap-Cached-Schema': SCHEMA,
    'X-CTAmap-Cached-Root-Version': ROOT,
    'X-CTAmap-Cached-Revision': revOf(ROOT),
    'Content-Length': String(budget - 6),
  })
  try {
    let conditional = null
    await assert.rejects(
      () => requestNativeImmutable({
        url: URL_ALL,
        params: { ...PARAMS },
        maxStoredBytes: budget,
        fetchImpl: async (_url, init) => {
          conditional = init.headers['If-None-Match'] || null
          return new Response(null, { status: 304 })
        },
      }),
      (error) => error && error.status === 0 && /无法解析/.test(error.message),
    )
    assert.equal(conditional, `"${revOf(ROOT)}"`, 'headers still authorize the conditional read')
    assert.equal(spy.entries.size, 0, 'oversized multibyte entry is dropped')
  } finally {
    restore()
  }
})

test('immutable cache: multibyte body within budget is accepted exactly; text fallback counts exactly past the safe-skip length', async () => {
  const spy = createSpyCache({ mode: 'stream', chunkSize: 700 })
  const restore = withSpyCaches(spy)
  const budget = 4096
  const keyUrl = buildKeyUrl({ year: 1999, level: 'province', province: 'all', rootVersion: ROOT })
  // Mostly ASCII with some CJK: UTF-8 bytes fit the budget while the UTF-16
  // length exceeds budget/3, so this entry cannot take the guaranteed-skip path.
  const pad = `${'a'.repeat(2400)}${'行政区划'.repeat(90)}`
  const body = JSON.stringify({
    type: 'FeatureCollection', precision: 'native', rootVersion: ROOT,
    catalogueOnlyIds: [], features: [makeFeature(0)], pad,
  })
  const actualBytes = Buffer.byteLength(body, 'utf8')
  assert.ok(actualBytes <= budget, `setup: real bytes ${actualBytes} must fit ${budget}`)
  assert.ok(body.length > Math.floor(budget / 3),
    `setup: text length ${body.length} must exceed budget/3`)
  setRawEntry(spy, keyUrl, body, {
    'X-CTAmap-Cached-Schema': SCHEMA,
    'X-CTAmap-Cached-Root-Version': ROOT,
    'X-CTAmap-Cached-Revision': revOf(ROOT),
    'Content-Length': String(budget),
  })
  try {
    const value = await requestNativeImmutable({
      url: URL_ALL,
      params: { ...PARAMS },
      maxStoredBytes: budget,
      fetchImpl: async () => new Response(null, { status: 304 }),
    })
    assert.equal(value.features.length, 1)
    assert.equal(spy.entries.size, 1, 'in-budget multibyte entry is kept')
  } finally {
    restore()
  }
})

test('readCachedText: text-only stubs count multibyte bytes segment-exactly without splitting surrogate pairs', async () => {
  const { readCachedText, countUtf8BytesSegmented } = IMMUTABLE_FULLSCOPE_INTERNALS
  // Placed so the 8192-code-unit boundary lands inside a surrogate pair.
  const text = `${'a'.repeat(8191)}😀${'中'.repeat(2000)}`
  const exact = Buffer.byteLength(text, 'utf8')
  assert.equal(countUtf8BytesSegmented(text, 1 << 30), exact)
  // Early stop: bounded by the limit, never a full re-encode result.
  const limited = countUtf8BytesSegmented(text, 100)
  assert.ok(limited > 100 && limited < exact, `segmented count must stop early, got ${limited} vs ${exact}`)

  const makeMeta = (maxBytes) => ({
    entry: { status: 200, headers: new Headers(), async text() { return text } },
    maxBytes,
  })
  assert.equal(typeof (await readCachedText(makeMeta(exact))), 'string')
  assert.equal(await readCachedText(makeMeta(exact - 1)), null)
  // Guaranteed-skip path (text.length*3 fits) must not encode at all.
  const small = '中'.repeat(10)
  assert.equal(await readCachedText({
    entry: { status: 200, headers: new Headers(), async text() { return small } },
    maxBytes: 4096,
  }), small)
})

test('immutable cache: weird Content-Length values never widen the budget and never reject an in-budget body on their own', async () => {
  const spy = createSpyCache({ mode: 'stream', chunkSize: 512 })
  const restore = withSpyCaches(spy)
  const budget = 4096
  const keyUrl = buildKeyUrl({ year: 1999, level: 'province', province: 'all', rootVersion: ROOT })
  const body = JSON.stringify({
    type: 'FeatureCollection', precision: 'native', rootVersion: ROOT,
    catalogueOnlyIds: [], features: [makeFeature(0)],
  })
  const actualBytes = Buffer.byteLength(body, 'utf8')
  assert.ok(actualBytes < budget)
  const baseHeaders = {
    'X-CTAmap-Cached-Schema': SCHEMA,
    'X-CTAmap-Cached-Root-Version': ROOT,
    'X-CTAmap-Cached-Revision': revOf(ROOT),
  }
  try {
    // Non-numeric, empty, negative, padded, and over-long digit values are not
    // size proofs: the body is measured and the in-budget entry stays usable.
    // (Full-width digits are not valid header bytes and cannot be stored.)
    for (const header of ['abc', '', '-1', '4096 4096', '0x1000', '0000', '000004096', '1e3', ' 4096 ']) {
      setRawEntry(spy, keyUrl, body, { ...baseHeaders, 'Content-Length': header })
      spy.counters.bodyAccess = 0
      spy.counters.bodyReads = 0
      const value = await requestNativeImmutable({
        url: URL_ALL,
        params: { ...PARAMS },
        maxStoredBytes: budget,
        fetchImpl: async () => new Response(null, { status: 304 }),
      })
      assert.equal(value.features.length, 1, `Content-Length=${JSON.stringify(header)} must not reject the body`)
    }

    // A header above the budget is a cheap reject (fail-closed, unchanged):
    // no If-None-Match is authorized from that entry, so the server 200 path
    // runs without a conditional request.
    setRawEntry(spy, keyUrl, body, { ...baseHeaders, 'Content-Length': String(budget + 1) })
    spy.counters.bodyAccess = 0
    const conditionalCalls = []
    const fresh = await requestNativeImmutable({
      url: URL_ALL,
      params: { ...PARAMS },
      maxStoredBytes: budget,
      fetchImpl: async (_url, init) => {
        conditionalCalls.push(init.headers['If-None-Match'] || null)
        return new Response(JSON.stringify({
          type: 'FeatureCollection', precision: 'native', rootVersion: ROOT,
          catalogueOnlyIds: [], features: [makeFeature(0)],
        }), { status: 200, headers: { 'X-CTAmap-Immutable-Revision': revOf(ROOT) } })
      },
    })
    assert.equal(fresh.features.length, 1)
    assert.equal(conditionalCalls[0], null, 'over-budget header entry is not used for If-None-Match')
    assert.equal(spy.counters.bodyAccess, 0, 'over-budget header entry body is never read')
  } finally {
    restore()
  }
})

test('readCachedText: arrayBuffer fallback uses buffer.byteLength, not the stored header', async () => {
  const { readCachedText } = IMMUTABLE_FULLSCOPE_INTERNALS
  const pad = '行政区划'.repeat(400)
  const text = JSON.stringify({ ok: true, pad })
  const bytes = Buffer.byteLength(text, 'utf8')
  const buffer = Buffer.from(text, 'utf8')
  const makeMeta = (maxBytes) => ({
    entry: {
      status: 200,
      headers: new Headers({ 'Content-Length': '10' }),
      async arrayBuffer() { return buffer.buffer.slice(buffer.byteOffset, buffer.byteOffset + buffer.byteLength) },
    },
    maxBytes,
  })
  assert.equal(await readCachedText(makeMeta(bytes)), text)
  assert.equal(await readCachedText(makeMeta(bytes - 1)), null)
  assert.ok(bytes > 10)
})

test('readCachedText: text-only fallback rejects oversized multibyte text via segmented count, accepts in-budget text', async () => {
  const { readCachedText } = IMMUTABLE_FULLSCOPE_INTERNALS
  const budget = 4096
  // Pure CJK: text.length 2640 (looks small, under the budget) but UTF-8 bytes
  // 7920, i.e. ~2x the 4096 budget.
  const oversizedText = '行政区划原始精度'.repeat(330)
  const oversizedBytes = Buffer.byteLength(oversizedText, 'utf8')
  assert.ok(oversizedText.length <= budget, 'setup: text length must look small')
  assert.ok(oversizedBytes > budget * 1.9, 'setup: real bytes must exceed the budget')
  assert.equal(await readCachedText({
    entry: { status: 200, headers: new Headers(), async text() { return oversizedText } },
    maxBytes: budget,
  }), null, 'segmented counting must reject oversized CJK text')

  // Mixed ASCII+CJK fitting the budget but past text.length*3 skip threshold.
  const fittingText = `{"pad":"${'a'.repeat(2400)}${'行政区划'.repeat(90)}"}`
  const fittingBytes = Buffer.byteLength(fittingText, 'utf8')
  assert.ok(fittingBytes <= budget, `setup: real bytes ${fittingBytes} must fit`)
  assert.ok(fittingText.length > Math.floor(budget / 3), 'setup: must not take the safe-skip path')
  assert.equal(await readCachedText({
    entry: { status: 200, headers: new Headers(), async text() { return fittingText } },
    maxBytes: budget,
  }), fittingText)
  assert.equal(await readCachedText({
    entry: { status: 200, headers: new Headers(), async text() { return fittingText } },
    maxBytes: fittingBytes - 1,
  }), null)
})

test('readCachedText: DataView/int8 stream chunks count real bytes and abort stops a long local read', async () => {
  const { readCachedText } = IMMUTABLE_FULLSCOPE_INTERNALS
  const text = JSON.stringify({ ok: true, pad: '行政区划'.repeat(200) })
  const bytes = encoder.encode(text)
  const exact = Buffer.byteLength(text, 'utf8')
  const makeStream = (view) => {
    let offset = 0
    let cancelled = 0
    return {
      get cancelled() { return cancelled },
      body: new ReadableStream({
        pull(controller) {
          if (offset >= bytes.length) { controller.close(); return }
          const slice = bytes.slice(offset, offset + 512)
          offset += 512
          // DataView over the same bytes: instanceof Uint8Array is false but
          // byteLength is real, so it must still be counted.
          controller.enqueue(view === 'dataview'
            ? new DataView(slice.buffer, slice.byteOffset, slice.byteLength)
            : new Int8Array(slice.buffer, slice.byteOffset, slice.byteLength))
        },
        cancel() { cancelled += 1 },
      }),
    }
  }
  for (const view of ['dataview', 'int8']) {
    const stream = makeStream(view)
    assert.equal(await readCachedText({ entry: { status: 200, headers: new Headers(), body: stream.body }, maxBytes: exact }), text)
    assert.equal(await readCachedText({ entry: { status: 200, headers: new Headers(), body: makeStream(view).body }, maxBytes: exact - 1 }), null)
  }

  // Abort during a long local read: rejects with AbortError and cancels the reader.
  // The stream keeps yielding chunks so the abort (after a few chunks) must
  // interrupt the loop instead of running to completion.
  let pulls = 0
  const longBody = new ReadableStream({
    async pull(controller) {
      pulls += 1
      await new Promise((resolve) => setTimeout(resolve, 1))
      controller.enqueue(bytes.slice(0, 64))
    },
    cancel() { cancelledLong += 1 },
  })
  let cancelledLong = 0
  const pending = readCachedText(
    { entry: { status: 200, headers: new Headers(), body: longBody }, maxBytes: exact * 100 },
    () => pulls >= 3,
  )
  await assert.rejects(() => pending, (error) => error && (error.aborted === true || error.name === 'AbortError'))
  assert.ok(cancelledLong >= 1, 'aborted read cancels the body reader')
})

test('immutable cache cancellation race: abort while deferred 304 body decode is pending rejects and keeps the cache untouched', async () => {
  const spy = createSpyCache()
  const restore = withSpyCaches(spy)
  const body = streamedBody({ features: [makeFeature(0)] })
  const rev = revOf(ROOT)
  try {
    await requestNativeImmutable({
      url: URL_ALL,
      params: { ...PARAMS },
      fetchImpl: async () => streamResponse(body, { headers: { 'X-CTAmap-Immutable-Revision': rev } }),
      onPartial: () => {},
    })
    assert.equal(spy.entries.size, 1)

    const release = {}
    spy.gate.current = new Promise((resolve) => { release.resolve = resolve })
    const controller = new AbortController()
    const pending = requestNativeImmutable({
      url: URL_ALL,
      params: { ...PARAMS },
      fetchImpl: async () => new Response(null, { status: 304, headers: { ETag: `"${rev}"` } }),
      onPartial: () => {},
    }, controller.signal)

    // Wait until the deferred cached body decode has actually started.
    const deadline = Date.now() + 1000
    while (spy.stats().textStarted < 1 && Date.now() < deadline) {
      await new Promise((resolve) => setTimeout(resolve, 1))
    }
    assert.equal(spy.stats().textStarted, 1)
    controller.abort()
    release.resolve()
    await assert.rejects(
      () => pending,
      (error) => error && (error.aborted === true || error.name === 'AbortError'),
    )
    assert.equal(spy.entries.size, 1, 'cancelled 304 read must not delete the stored entry')
  } finally {
    restore()
  }
})

test('immutable cache root protection: 304 body root mismatch is rejected and dropped; other-root entries never send If-None-Match', async () => {
  const spy = createSpyCache()
  const restore = withSpyCaches(spy)
  try {
    // Wrong-root cached body under a header that claims ROOT2.
    const wrongBody = JSON.stringify({
      type: 'FeatureCollection',
      precision: 'native',
      rootVersion: ROOT,
      catalogueOnlyIds: [],
      features: [makeFeature(0)],
    })
    const keyUrl2 = buildKeyUrl({ year: 1999, level: 'province', province: 'all', rootVersion: ROOT2 })
    spy.entries.set(keyUrl2, {
      body: wrongBody,
      headers: new Headers({
        'X-CTAmap-Cached-Schema': SCHEMA,
        'X-CTAmap-Cached-Root-Version': ROOT2,
        'X-CTAmap-Cached-Revision': revOf(ROOT2),
        'Content-Length': String(Buffer.byteLength(wrongBody, 'utf8')),
      }),
    })
    let sawIfNoneMatch = false
    await assert.rejects(
      () => requestNativeImmutable({
        url: URL_ALL,
        params: { ...PARAMS, rootVersion: ROOT2 },
        fetchImpl: async (_url, init) => {
          sawIfNoneMatch = Boolean(init.headers['If-None-Match'])
          return new Response(null, { status: 304 })
        },
      }),
      (error) => error && error.code === 'stale_root_version' && error.status === 200,
    )
    assert.equal(sawIfNoneMatch, true)
    assert.equal(spy.entries.size, 0, 'mismatched cached entry is deleted')

    // An entry stored for ROOT is not used for a ROOT2 request.
    await requestNativeImmutable({
      url: URL_ALL,
      params: { ...PARAMS },
      fetchImpl: async () => new Response(JSON.stringify({
        type: 'FeatureCollection', precision: 'native', rootVersion: ROOT,
        catalogueOnlyIds: [], features: [makeFeature(0)],
      }), { status: 200, headers: { 'X-CTAmap-Immutable-Revision': revOf(ROOT) } }),
    })
    const root2Body = JSON.stringify({
      type: 'FeatureCollection', precision: 'native', rootVersion: ROOT2,
      catalogueOnlyIds: [], features: [makeFeature(1)],
    })
    let sentConditional = null
    const fresh = await requestNativeImmutable({
      url: URL_ALL,
      params: { ...PARAMS, rootVersion: ROOT2 },
      fetchImpl: async (_url, init) => {
        sentConditional = init.headers['If-None-Match'] || null
        return new Response(root2Body, {
          status: 200,
          headers: { 'X-CTAmap-Immutable-Revision': revOf(ROOT2) },
        })
      },
    })
    assert.equal(sentConditional, null)
    assert.equal(fresh.rootVersion, ROOT2)
  } finally {
    restore()
  }
})

function fakeJsonResponse(obj) {
  return {
    ok: true,
    status: 200,
    headers: new Headers({ 'Content-Type': 'application/json' }),
    async json() { return obj },
  }
}

function smallCollection(year) {
  return {
    type: 'FeatureCollection',
    features: [{
      type: 'Feature',
      properties: {
        featureId: `prov-110000-${year}`, code: '110000', name: '合成省',
        year, level: 'province', provinceCode: '110000',
      },
      geometry: { type: 'Polygon', coordinates: [[[115, 39], [117, 39], [117, 41], [115, 41], [115, 39]]] },
    }],
  }
}

test('sizeOfResult early stop: oversized result walk is bounded by the cache byte budget (decision unchanged)', async () => {
  const previousFetch = globalThis.fetch
  try {
    // One leaf object referenced many times: every visit reads the getter once.
    let leafReads = 0
    const leaf = {}
    Object.defineProperty(leaf, 'v', { enumerable: true, get() { leafReads += 1; return 1 } })
    const coordinates = new Array(700_000).fill(leaf)
    const big = {
      type: 'FeatureCollection',
      features: [{
        type: 'Feature',
        properties: {
          featureId: 'prov-110000', code: '110000', name: '合成省',
          year: 2001, level: 'province', provinceCode: '110000',
        },
        geometry: { type: 'Polygon', coordinates },
      }],
    }
    const calls = []
    globalThis.fetch = async (url) => {
      const target = String(url)
      calls.push(target)
      return fakeJsonResponse(target.includes('year=2001') ? big : smallCollection(2002))
    }

    const first = await atlasApi.fetchFeatures({ year: 2001, level: 'province', province: 'all' })
    assert.equal(first.features.length, 1)
    // Old walk visited all 700,000 leaves (about 1.4M nodes < 2M node cap) before
    // rejecting the entry for exceeding the 8 MiB feature cache budget. New walk
    // stops as soon as the running estimate exceeds that budget (~280k leaves).
    assert.ok(leafReads > 1_000, `expected a real walk, got ${leafReads}`)
    assert.ok(leafReads < 350_000, `expected bounded walk, got ${leafReads}`)

    // Budget-rejected result stays uncached exactly as before.
    await atlasApi.fetchFeatures({ year: 2001, level: 'province', province: 'all' })
    assert.equal(calls.filter((url) => url.includes('year=2001')).length, 2)

    // A small result within budget is still cached across reads.
    const smallA = await atlasApi.fetchFeatures({ year: 2002, level: 'province', province: 'all' })
    const smallB = await atlasApi.fetchFeatures({ year: 2002, level: 'province', province: 'all' })
    assert.equal(smallA.features.length, 1)
    assert.equal(smallB.features.length, 1)
    assert.equal(calls.filter((url) => url.includes('year=2002')).length, 1)
  } finally {
    globalThis.fetch = previousFetch
  }
})
