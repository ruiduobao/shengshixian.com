import test from 'node:test'
import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import {
  DRILL_NOTICE_UNBOUND,
  filterFeaturesForDrill,
  resolveDrillFeatures,
  nextDrillLevel,
  drillReturnTarget
} from '../src/atlas/drilldown.js'
import { createParentRelationLoader } from '../src/atlas/parentRelations.js'

const sha = (value) => createHash('sha256').update(value).digest('hex')
const feature = (featureId, level, code, year = 2023, provinceCode = '370000') => ({
  featureId, code, name: featureId, level, provinceCode, year,
  properties: { featureId, code, name: featureId, level, provinceCode, year },
  geometry: { type: 'Polygon', coordinates: [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]] }
})

const pref = feature('pref-370700', 'prefecture', '370700')
const countyA = feature('county-a', 'county', '370701')
const countyB = feature('county-b', 'county', '370702')
const countyC = feature('county-c', 'county', '370703')
const parent = { level: 'prefecture', featureId: pref.featureId, code: pref.code, provinceCode: '370000', year: 2023 }

function relation({ childCount = 2, counties = {
  'county-a': { parentFeatureId: 'pref-370700', relationStatus: 'resolved_prefecture' },
  'county-b': { parentFeatureId: 'pref-370700', relationStatus: 'resolved_prefecture' }
} } = {}) {
  return {
    schema: 'ctamap.public-parent-relation.compact.v1', year: 2023,
    provinceFeatureId: 'prov-370000', sourceVersionId: 'source-v1',
    prefectures: {
      'pref-370700': {
        parentFeatureId: 'prov-370000', relationStatus: 'resolved_province',
        childCount, noLowerLevel: childCount === 0, childrenStatus: childCount === 0 ? 'no_lower_level' : 'has_children'
      }
    },
    counties
  }
}

test('drill chain and return target are bounded', () => {
  assert.equal(nextDrillLevel('province'), 'prefecture')
  assert.equal(nextDrillLevel('prefecture'), 'county')
  assert.deepEqual(drillReturnTarget({ level: 'province', provinceCode: '370000' }), {
    level: 'province', province: 'all', label: '返回省级', title: '返回全国省级地图'
  })
  assert.equal(drillReturnTarget({ level: 'prefecture', provinceCode: '370000' }).province, '370000')
})

test('resolved relation filters only complete same-year loaded children', () => {
  const result = resolveDrillFeatures([countyA, countyB], {
    level: 'county', year: 2023, provinceCode: '370000', relationProvinceCode: '370000',
    drillParent: parent, parentFeature: pref, relationDoc: relation(), complete: true, loadedScopeValid: true
  })
  assert.equal(result.binding, 'resolved')
  assert.deepEqual(result.features.map((item) => item.featureId), ['county-a', 'county-b'])
})

test('unknown parent, missing child count, partial allowed set, or incomplete load preserves province list', () => {
  const all = [countyA, countyB, countyC]
  const cases = [
    relation({ childCount: null }),
    relation({ childCount: 2, counties: { 'county-a': { parentFeatureId: 'pref-370700', relationStatus: 'resolved_prefecture' } } }),
    relation({ childCount: 2, counties: {
      'county-a': { parentFeatureId: 'pref-370700', relationStatus: 'resolved_prefecture' },
      'county-unknown': { parentFeatureId: null, relationStatus: 'unknown_parent_row_missing' }
    } })
  ]
  for (const relationDoc of cases) {
    const result = resolveDrillFeatures(all, {
      level: 'county', year: 2023, provinceCode: '370000', relationProvinceCode: '370000',
      drillParent: parent, parentFeature: pref, relationDoc, complete: true, loadedScopeValid: true
    })
    assert.equal(result.binding, 'unbound')
    assert.deepEqual(result.features, all)
    assert.equal(result.notice, DRILL_NOTICE_UNBOUND)
  }
  const loading = resolveDrillFeatures(all, {
    level: 'county', year: 2023, provinceCode: '370000', relationProvinceCode: '370000',
    drillParent: parent, parentFeature: pref, relationDoc: relation(), complete: false, loading: true, loadedScopeValid: false
  })
  assert.equal(loading.binding, 'unbound')
  assert.deepEqual(loading.features, all)
})

test('no lower level requires explicit numeric childCount zero', () => {
  const empty = relation({ childCount: 0, counties: {} })
  const result = resolveDrillFeatures([countyA], {
    level: 'county', year: 2023, provinceCode: '370000', relationProvinceCode: '370000',
    drillParent: parent, parentFeature: pref, relationDoc: empty, complete: true, loadedScopeValid: true
  })
  assert.equal(result.binding, 'no_lower_level')
  assert.deepEqual(result.features, [])
  const missingCount = relation({ childCount: '' , counties: {} })
  const fallback = resolveDrillFeatures([countyA], {
    level: 'county', year: 2023, provinceCode: '370000', relationProvinceCode: '370000',
    drillParent: parent, parentFeature: pref, relationDoc: missingCount, complete: true, loadedScopeValid: true
  })
  assert.equal(fallback.binding, 'unbound')
  assert.deepEqual(fallback.features, [countyA])
})

test('parent relation index and document caches are isolated across roots and late A cannot poison B', async () => {
  const docs = [relation(), { ...relation(), sourceVersionId: 'source-v2', counties: { 'county-c': { parentFeatureId: 'pref-370700', relationStatus: 'resolved_prefecture' } } }]
  const payloads = docs.map((doc) => Buffer.from(JSON.stringify(doc), 'utf8'))
  let indexCalls = 0
  let fileCalls = 0
  let releaseA
  const waitA = new Promise((resolve) => { releaseA = resolve })
  const fetchImpl = async (url) => {
    if (String(url).endsWith('/index.json')) {
      indexCalls += 1
      const i = indexCalls === 1 ? 0 : 1
      if (i === 0) await waitA
      return new Response(JSON.stringify({
        schema: 'ctamap.public-parent-relation-index.v2', sourceVersionId: docs[i].sourceVersionId,
        years: { '2023': { '370000': { key: `by-year/${i}.json`, bytes: payloads[i].length, sha256: sha(payloads[i]), provinceFeatureId: 'prov-370000' } } }
      }), { status: 200 })
    }
    fileCalls += 1
    const i = String(url).endsWith('/1.json') ? 1 : 0
    return new Response(payloads[i], { status: 200 })
  }
  const loader = createParentRelationLoader({ fetchImpl, subtleImpl: globalThis.crypto?.subtle })
  const a = loader.load(2023, '370000', { rootVersion: 'root-A' })
  await new Promise((resolve) => setTimeout(resolve, 5))
  const b = await loader.load(2023, '370000', { rootVersion: 'root-B' })
  assert.equal(b.sourceVersionId, 'source-v2')
  assert.equal(b.counties['county-c'].parentFeatureId, 'pref-370700')
  releaseA()
  const lateA = await a
  assert.equal(lateA.sourceVersionId, 'source-v1')
  const bAgain = await loader.load(2023, '370000', { rootVersion: 'root-B' })
  assert.equal(bAgain.sourceVersionId, 'source-v2')
  assert.equal(bAgain.counties['county-c'].parentFeatureId, 'pref-370700')
  assert.ok(indexCalls >= 2)
  assert.ok(fileCalls >= 2)
})
