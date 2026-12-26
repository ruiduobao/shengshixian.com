import test from 'node:test'
import assert from 'node:assert/strict'
import {
  fetchFeatures,
  fetchNativeFeatures,
  prepareNativeMetaAndCounts,
  setNativeRootVersion
} from '../src/atlas/api.js'

const ROOT = 'a'.repeat(64)

function jsonResponse(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' }
  })
}

test('api.js: valid native empty range is success-empty (not validation failure)', async () => {
  setNativeRootVersion('')
  globalThis.fetch = async () => jsonResponse({
    type: 'FeatureCollection',
    year: 2026,
    level: 'province',
    province: '110000',
    precision: 'native',
    rootVersion: ROOT,
    features: [],
    catalogueOnlyIds: []
  })
  const result = await fetchNativeFeatures({ year: 2026, level: 'province', province: '110000' })
  assert.equal(result.rejected, false)
  assert.deepEqual(result.features, [])
  assert.equal(result.empty, true)
  assert.equal(result.rootVersion, ROOT)
})

test('api.js: single-feature empty response remains not-found validation error', async () => {
  setNativeRootVersion('')
  globalThis.fetch = async () => jsonResponse({
    type: 'FeatureCollection',
    year: 2026,
    level: 'province',
    province: '110000',
    precision: 'native',
    rootVersion: ROOT,
    featureId: 'f1',
    features: [],
    catalogueOnlyIds: []
  })
  await assert.rejects(
    () => fetchNativeFeatures({ year: 2026, level: 'province', province: '110000', featureId: 'f1' }),
    /未找到请求的原始精度要素 f1/
  )
})

test('api.js: legacy-errors sanitize masks internal text in HTTP errors', async () => {
  setNativeRootVersion('')
  globalThis.fetch = async () => jsonResponse({
    error: 'NATIVE_FEATURES_PHASE_ROOT_SHA256 missing SELECT * FROM topology_features',
    code: 'unavailable'
  }, 500)
  await assert.rejects(
    () => fetchFeatures({ year: 2023, level: 'province', province: '110000' }),
    (error) => {
      assert.equal(error.status, 500)
      assert.equal(error.code, 'unavailable')
      assert.doesNotMatch(error.message, /NATIVE_FEATURES_PHASE_ROOT_SHA256/)
      assert.doesNotMatch(error.message, /SELECT \* FROM topology_features/)
      assert.match(error.message, /\[已隐藏\]/)
      return true
    }
  )
})

test('api.js: legacy-a11y prepareNativeMetaAndCounts coalesces/caches meta+counts', async () => {
  setNativeRootVersion('')
  let calls = 0
  globalThis.fetch = async (url) => {
    calls += 1
    assert.match(String(url), /\/api\/native-features-meta\?year=2024&level=province/)
    return jsonResponse({
      ok: true,
      precision: 'native',
      rootVersion: ROOT,
      scope: 'full',
      fullCoverage: true,
      partial: false,
      previewOnly: false,
      coverage: null,
      overlay: null,
      levelCounts: { year: 2024, province: 1, prefecture: 2, county: 3, total: 6 }
    })
  }
  const first = await prepareNativeMetaAndCounts(2024)
  assert.equal(first.meta.rootVersion, ROOT)
  assert.equal(first.counts.total, 6)
  const second = await prepareNativeMetaAndCounts(2024)
  assert.equal(second.meta.rootVersion, ROOT)
  assert.equal(second.counts.province, 1)
  assert.equal(calls, 1)
})
