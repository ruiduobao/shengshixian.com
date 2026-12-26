/*
 * R5 lightweight review regressions: relation root isolation, drill return stack,
 * Compare national fallback, and 1280x720/sidebar presentation contracts.
 * Synthetic fixtures only; no network, browser, build, or site writes.
 * Run: node --test qa/test_atlas_r5_review.mjs
 */
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import { webcrypto } from 'node:crypto'
import { createParentRelationLoader } from '../src/atlas/parentRelations.js'
import { resolveDrillFeatures } from '../src/atlas/drilldown.js'

const ATLAS = fs.readFileSync(new URL('../src/views/Atlas.vue', import.meta.url), 'utf8')
const TEMPLATE = ATLAS.slice(ATLAS.indexOf('<template>'), ATLAS.lastIndexOf('</template>'))
const ROOT_A = 'a'.repeat(64)
const ROOT_B = 'b'.repeat(64)

function relationDoc(root) {
  return {
    schema: 'ctamap.public-parent-relation.compact.v1',
    year: 2023,
    provinceFeatureId: `province-${root}`,
    sourceVersionId: `source-${root}`,
    prefectures: {
      [`pref-${root}`]: {
        parentFeatureId: `province-${root}`,
        relationStatus: 'resolved_province',
        childCount: 1,
        noLowerLevel: false,
        childrenStatus: 'has_children'
      }
    },
    counties: {
      [`county-${root}`]: {
        parentFeatureId: `pref-${root}`,
        relationStatus: 'resolved_prefecture'
      }
    }
  }
}

function response(body, bytes = null) {
  const raw = bytes || new TextEncoder().encode(JSON.stringify(body))
  return {
    ok: true,
    async json() { return JSON.parse(new TextDecoder().decode(raw)) },
    async arrayBuffer() { return raw.buffer.slice(raw.byteOffset, raw.byteOffset + raw.byteLength) }
  }
}

async function makeFetch() {
  const docs = { [ROOT_A]: relationDoc(ROOT_A), [ROOT_B]: relationDoc(ROOT_B) }
  const indexes = {}
  for (const root of [ROOT_A, ROOT_B]) {
    const raw = new TextEncoder().encode(JSON.stringify(docs[root]))
    const digest = new Uint8Array(await webcrypto.subtle.digest('SHA-256', raw))
    indexes[root] = {
      schema: 'ctamap.public-parent-relation-index.v2',
      sourceVersionId: `source-${root}`,
      years: { '2023': { '510000': {
        key: `by-year/${root}.json`,
        bytes: raw.byteLength,
        sha256: Array.from(digest, (b) => b.toString(16).padStart(2, '0')).join(''),
        provinceFeatureId: `province-${root}`
      } } }
    }
  }
  const pendingA = {}
  let indexCalls = 0
  let fileCalls = 0
  const fetchImpl = async (url) => {
    if (String(url).endsWith('/index.json')) {
      indexCalls += 1
      if (indexCalls === 1) return await new Promise((resolve) => { pendingA.resolve = () => resolve(response(indexes[ROOT_A])) })
      return response(indexes[ROOT_B])
    }
    fileCalls += 1
    const root = String(url).includes(ROOT_A) ? ROOT_A : ROOT_B
    const raw = new TextEncoder().encode(JSON.stringify(docs[root]))
    return response(null, raw)
  }
  return { fetchImpl, pendingA, counts: () => ({ indexCalls, fileCalls }) }
}

test('parent relation index and document caches are isolated by rootVersion', async () => {
  const fixture = await makeFetch()
  const loader = createParentRelationLoader({
    fetchImpl: fixture.fetchImpl,
    basePath: '/relations',
    subtleImpl: webcrypto.subtle
  })
  const old = loader.load(2023, '510000', { rootVersion: ROOT_A })
  await new Promise((resolve) => setTimeout(resolve, 0))
  const current = await loader.load(2023, '510000', { rootVersion: ROOT_B })
  assert.equal(current.prefectures[`pref-${ROOT_B}`].childCount, 1)
  fixture.pendingA.resolve()
  const stale = await old
  assert.equal(stale.prefectures[`pref-${ROOT_A}`].childCount, 1)
  const before = fixture.counts()
  const currentAgain = await loader.load(2023, '510000', { rootVersion: ROOT_B })
  assert.equal(currentAgain, current)
  assert.deepEqual(fixture.counts(), before, 'slow old-root response must not evict or overwrite current-root cache')
})

test('drill semantics retain unresolved counties and distinguish explicit no-lower-level', () => {
  const features = [{ featureId: 'county-u', level: 'county', year: 1993, provinceCode: '510000' }]
  const unknown = resolveDrillFeatures(features, {
    level: 'county', year: 1993,
    provinceCode: '510000', relationProvinceCode: '510000',
    drillParent: { level: 'prefecture', featureId: 'pref-missing', provinceCode: '510000', year: 1993 },
    parentFeature: { featureId: 'pref-missing', level: 'prefecture', year: 1993, provinceCode: '510000' },
    relationDoc: {
      schema: 'ctamap.public-parent-relation.compact.v1', year: 1993,
      prefectures: { 'pref-missing': { childCount: 0, noLowerLevel: true, childrenStatus: 'no_lower_level' } },
      counties: {}
    }
  })
  assert.equal(unknown.binding, 'no_lower_level')
  assert.deepEqual(unknown.features, [])

  const incomplete = resolveDrillFeatures(features, {
    level: 'county', year: 1998,
    provinceCode: '500000', relationProvinceCode: '500000',
    drillParent: { level: 'prefecture', featureId: 'pref-500100', provinceCode: '500000', year: 1998 },
    parentFeature: { featureId: 'pref-500100', level: 'prefecture', year: 1998, provinceCode: '500000' },
    relationDoc: {
      schema: 'ctamap.public-parent-relation.compact.v1', year: 1998,
      prefectures: { 'pref-500100': { childCount: 1, noLowerLevel: false, childrenStatus: 'has_children' } },
      counties: { 'county-u': { parentFeatureId: null, relationStatus: 'unknown_parent_row_missing' } }
    }
  })
  assert.equal(incomplete.binding, 'unbound')
  assert.deepEqual(incomplete.features, features, 'missing parent rows must not silently remove counties')
})

test('Atlas keeps the two-step drill return stack and national Compare fallback', () => {
  assert.match(ATLAS, /const drillStack = ref\(/)
  assert.match(ATLAS, /const nextStack = drillStack\.value\.slice\(0, -1\)/)
  assert.match(ATLAS, /drillStack\.value = nextStack/)
  assert.match(ATLAS, /const nextStack = currentLevel === 'province'/)
  assert.match(ATLAS, /else prov = 'all'/)
  assert.match(ATLAS, /has-drill': drillActive/)
  assert.match(TEMPLATE, /@drill="onMapDrill"/)
  assert.match(TEMPLATE, /@click="backFromDrill"/)
})

test('Atlas presentation leaves the toolbar, return button, year card, and sidebar clean', () => {
  assert.doesNotMatch(TEMPLATE, /基底统计|00 载体|实际绘图/)
  assert.doesNotMatch(TEMPLATE, /class="rail__counts"/)
  assert.match(ATLAS, /\.stage\.has-detail \.tools \{\s*top: 88px/)
  assert.match(ATLAS, /\.drill-rail \{[\s\S]*?display: grid/)
  assert.match(TEMPLATE, /class="drill-rail"/)
})
