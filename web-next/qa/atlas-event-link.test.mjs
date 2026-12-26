import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'

import {
  CHANGES_INDEX_URL,
  buildEventHref,
  buildEventIdentityIndex,
  createChangesIndexStore,
  findMatchingEvents,
  normalizeFeatureIdentity
} from '../src/atlas/eventLink.js'

// 默认单测只使用精简代表记录；真实 2447 条快照通过显式环境变量
// CTAMAP_CHANGES_INDEX 指向 changes/index.json 后追加全量核验，快照不进入 web-next。
const TARGET_EVENT = {
  id: 'modern-EVT-2001-010',
  year: 2002,
  title: '撤销县级余杭市，设立杭州市余杭区',
  type: '撤销设立',
  province: '浙江省',
  name: '余杭区',
  code: '330110',
  level: 'county',
  beforeName: '余杭市',
  beforeCode: '330184',
  afterName: '余杭区',
  afterCode: '330110',
  before: {
    featureId: '812db4de6b9d74b29decfa409dd432b7ac2bd2ab8a4b5187229396821a6defb2',
    code: '330184',
    name: '余杭市',
    level: 'county',
    provinceCode: '330000',
    provinceName: '浙江省',
    year: 2001,
    kind: '县级市'
  },
  after: {
    featureId: 'b7dce5f19728b01d55e1445002c593749f567c2edc8752d66e288a9d72c28b5d',
    code: '330110',
    name: '余杭区',
    level: 'county',
    provinceCode: '330000',
    provinceName: '浙江省',
    year: 2002,
    kind: '市辖区'
  }
}

const YUHANG_SPLIT_2022 = {
  id: 'modern-EVT-2021-014',
  year: 2022,
  title: '余杭区 撤销；设立 临平区',
  type: '撤销设立',
  province: '浙江省',
  name: '临平区',
  code: '330113',
  level: 'county',
  beforeName: '余杭区',
  beforeCode: '330110',
  afterName: '临平区',
  afterCode: '330113',
  before: {
    featureId: '376dd602de52049c40fbde485baa5aae400ba93516d1a72c55baccb4755758c7',
    code: '330110',
    name: '余杭区',
    level: 'county',
    provinceCode: '330000',
    provinceName: '浙江省',
    year: 2021,
    kind: '市辖区'
  },
  after: {
    featureId: 'd971f884f75754b304d1abe95036f56f91fef00cfefef0312684fe97b17bc8a5',
    code: '330113',
    name: '临平区',
    level: 'county',
    provinceCode: '330000',
    provinceName: '浙江省',
    year: 2022,
    kind: '市辖区'
  }
}

const TAIZHOU_AFTER_1984 = {
  id: 'early-1984-f976808fff',
  year: 1984,
  title: '撤销扬州地区和县级扬州市，设立地级扬州市',
  type: '撤销设立',
  name: '泰州市',
  code: '321201',
  level: 'county',
  beforeName: '扬州市',
  afterName: '泰州市',
  before: null,
  after: {
    featureId: 'fc68e41520ec95a8a9972ae14057e70cdd3a275bbde97b1431bb578cae76e6e6',
    code: '321201',
    name: '泰州市',
    level: 'county',
    provinceCode: '320000',
    provinceName: '江苏省',
    year: 1984,
    kind: '县级市'
  }
}

const TAIZHOU_BEFORE_1985 = {
  id: 'early-1985-c4936ada0f',
  year: 1985,
  title: '将泰县的泰西、朱庄两个乡划归泰州市',
  type: '划转',
  name: '泰县',
  code: '321028',
  level: 'county',
  beforeName: '泰州市',
  afterName: '泰县',
  before: {
    featureId: 'fc68e41520ec95a8a9972ae14057e70cdd3a275bbde97b1431bb578cae76e6e6',
    code: '321201',
    name: '泰州市',
    level: 'county',
    provinceCode: '320000',
    provinceName: '江苏省',
    year: 1984,
    kind: '县级市'
  },
  after: {
    featureId: 'f8a19022df6a7c4b72545cd6f5d153cf9ef3a2b3b76bffa3f247929bb885dcd3',
    code: '321028',
    name: '泰县',
    level: 'county',
    provinceCode: '320000',
    provinceName: '江苏省',
    year: 1985,
    kind: '县'
  }
}

const TAIZHOU_OLD_1983 = {
  id: 'early-1984-cac4277a6e',
  year: 1984,
  title: '撤销扬州地区和县级扬州市，设立地级扬州市',
  type: '撤销设立',
  name: '泰州市',
  code: '321201',
  level: 'county',
  beforeName: '泰州市',
  afterName: '泰州市',
  before: {
    featureId: '853055535ae656f2c92a9f65aa767727ff062f0fc19161ada8cf3721176d24c5',
    code: '322402',
    name: '泰州市',
    level: 'county',
    provinceCode: '320000',
    provinceName: '江苏省',
    year: 1983,
    kind: '县级市'
  },
  after: {
    featureId: 'fc68e41520ec95a8a9972ae14057e70cdd3a275bbde97b1431bb578cae76e6e6',
    code: '321201',
    name: '泰州市',
    level: 'county',
    provinceCode: '320000',
    provinceName: '江苏省',
    year: 1984,
    kind: '县级市'
  }
}

const ALL_FIXTURES = [
  TARGET_EVENT,
  YUHANG_SPLIT_2022,
  TAIZHOU_AFTER_1984,
  TAIZHOU_BEFORE_1985,
  TAIZHOU_OLD_1983
]

test('2002 余杭区：按 featureId + year + level 精确命中具体事件并生成出处链接', () => {
  const selectedAfter = {
    featureId: TARGET_EVENT.after.featureId,
    code: '330110',
    name: '余杭区',
    level: 'county',
    provinceCode: '330000',
    provinceName: '浙江省',
    year: 2002,
    kind: '市辖区'
  }
  const index = buildEventIdentityIndex(ALL_FIXTURES)
  const matches = index.find(selectedAfter)
  assert.equal(matches.length, 1)
  assert.equal(matches[0].id, 'modern-EVT-2001-010')
  assert.equal(matches[0].year, '2002')
  assert.equal(matches[0].href, '/changes/?view=history&year=2002&id=modern-EVT-2001-010')
  assert.deepEqual(matches[0].sides, ['after'])
  assert.equal(matches[0].title, '撤销县级余杭市，设立杭州市余杭区')

  // 公开 properties 嵌套形态也能读取同一身份，且特征对象不被修改。
  const propsOnly = Object.freeze({
    properties: Object.freeze({
      featureId: TARGET_EVENT.after.featureId,
      year: 2002,
      level: 'county',
      name: '余杭区'
    })
  })
  const nested = index.find(propsOnly)
  assert.equal(nested.length, 1)
  assert.equal(nested[0].id, 'modern-EVT-2001-010')
  assert.deepEqual(Object.keys(propsOnly.properties), ['featureId', 'year', 'level', 'name'])
})

test('2001 余杭市：命中变更前快照，但出处链接年份取事件年 2002 而非快照年 2001', () => {
  const selectedBefore = {
    featureId: TARGET_EVENT.before.featureId,
    name: '余杭市',
    code: '330184',
    level: 'county',
    year: 2001
  }
  const matches = findMatchingEvents([TAIZHOU_AFTER_1984, TARGET_EVENT, YUHANG_SPLIT_2022], selectedBefore)
  assert.equal(matches.length, 1)
  assert.equal(matches[0].id, 'modern-EVT-2001-010')
  assert.deepEqual(matches[0].sides, ['before'])
  assert.equal(matches[0].href, '/changes/?view=history&year=2002&id=modern-EVT-2001-010')
  assert.notEqual(matches[0].href, '/changes/?view=history&year=2001&id=modern-EVT-2001-010')
})

test('绝不把同名、同码或同层级当匹配：缺少精确身份一律不命中', () => {
  const index = buildEventIdentityIndex([TARGET_EVENT])
  const sameNameSameCode = [
    { featureId: 'ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff', year: 2002, level: 'county', name: '余杭区', code: '330110' },
    { featureId: '', year: 2002, level: 'county', name: '余杭区', code: '330110' },
    { year: 2002, level: 'county', name: '余杭区', code: '330110' },
    { featureId: null, year: '2002', level: 'county', name: '余杭区', code: '330110' }
  ]
  for (const feature of sameNameSameCode) {
    assert.deepEqual(index.find(feature), [], `不应按名称/代码误配：${JSON.stringify(feature)}`)
  }

  // featureId 相同但年份或层级不同，也不能按“大概是同一地”强行关联。
  const wrongYear = { featureId: TARGET_EVENT.after.featureId, year: 2001, level: 'county', name: '余杭区' }
  const wrongLevel = { featureId: TARGET_EVENT.after.featureId, year: 2002, level: 'prefecture', name: '余杭区' }
  const missingLevel = { featureId: TARGET_EVENT.after.featureId, year: 2002, name: '余杭区' }
  assert.deepEqual(index.find(wrongYear), [])
  assert.deepEqual(index.find(wrongLevel), [])
  assert.deepEqual(index.find(missingLevel), [])
  assert.equal(normalizeFeatureIdentity({ name: '余杭区', year: 2002, level: 'county' }), null)
})

test('同名同码的跨年事件不会互相误配（2002 余杭区 vs 2022 余杭区撤销设立）', () => {
  const index = buildEventIdentityIndex([TARGET_EVENT, YUHANG_SPLIT_2022])
  const selected2002 = {
    featureId: TARGET_EVENT.after.featureId,
    code: '330110',
    name: '余杭区',
    level: 'county',
    year: 2002
  }
  const selected2021 = {
    featureId: YUHANG_SPLIT_2022.before.featureId,
    code: '330110',
    name: '余杭区',
    level: 'county',
    year: 2021
  }
  assert.deepEqual(index.find(selected2002).map((item) => item.id), ['modern-EVT-2001-010'])
  assert.deepEqual(index.find(selected2021).map((item) => item.id), ['modern-EVT-2021-014'])
  // 只按名称/代码会同时撞上两条记录，但精确身份各归各。
  assert.deepEqual(index.find({ featureId: 'unknown', code: '330110', name: '余杭区', year: 2021, level: 'county' }), [])
})

test('同一要素可命中多个事件：全部列出、按事件年倒序且同身份去重', () => {
  const index = buildEventIdentityIndex(ALL_FIXTURES)
  const selected1984 = {
    featureId: 'fc68e41520ec95a8a9972ae14057e70cdd3a275bbde97b1431bb578cae76e6e6',
    code: '321201',
    name: '泰州市',
    level: 'county',
    year: 1984
  }
  const matches = index.find(selected1984)
  assert.deepEqual(matches.map((item) => item.id), [
    'early-1985-c4936ada0f',
    'early-1984-cac4277a6e',
    'early-1984-f976808fff'
  ])
  assert.deepEqual(matches.map((item) => item.year), ['1985', '1984', '1984'])
  assert.deepEqual(matches.map((item) => item.href), [
    '/changes/?view=history&year=1985&id=early-1985-c4936ada0f',
    '/changes/?view=history&year=1984&id=early-1984-cac4277a6e',
    '/changes/?view=history&year=1984&id=early-1984-f976808fff'
  ])
  assert.deepEqual(matches.map((item) => item.sides), [['before'], ['after'], ['after']])

  // 1983 年同名同层级的泰州市是另一个 featureId，只命中它自己的 before 侧。
  const selected1983 = {
    featureId: '853055535ae656f2c92a9f65aa767727ff062f0fc19161ada8cf3721176d24c5',
    code: '322402',
    name: '泰州市',
    level: 'county',
    year: 1983
  }
  assert.deepEqual(index.find(selected1983).map((item) => item.id), ['early-1984-cac4277a6e'])
  assert.deepEqual(index.find(selected1983)[0].sides, ['before'])

  // 同一事件若两侧恰好是同一身份，只返回一次并合并 sides。
  const bothSides = {
    id: 'synthetic-both-sides',
    year: 2000,
    title: '测试两侧同身份',
    before: { featureId: 'fid-same', year: 2000, level: 'county' },
    after: { featureId: 'fid-same', year: 2000, level: 'county' }
  }
  const deduped = buildEventIdentityIndex([bothSides]).find({ featureId: 'fid-same', year: 2000, level: 'county' })
  assert.equal(deduped.length, 1)
  assert.deepEqual(deduped[0].sides, ['before', 'after'])
})

test('负例：空侧、缺字段、非法 id/年份、非数组输入都不会制造错误关联或链接', () => {
  const malformed = [
    null,
    {},
    { id: 'bad/id', year: 2002, title: '非法 id', after: { featureId: 'fid-1', year: 2002, level: 'county' } },
    { id: 'bad-year', year: 1800, title: '非法年份', after: { featureId: 'fid-1', year: 2002, level: 'county' } },
    { id: 'no-side-feature', year: 2002, title: '侧缺 fid', after: { year: 2002, level: 'county' } },
    { id: 'no-side-year', year: 2002, title: '侧缺年份', after: { featureId: 'fid-1', level: 'county' } },
    { id: 'no-side-level', year: 2002, title: '侧缺层级', after: { featureId: 'fid-1', year: 2002, level: 'unknown' } }
  ]
  const index = buildEventIdentityIndex(malformed)
  // 仅 id 与事件 year 合法的 no-side-* 三条计入 eventCount，但它们都缺可匹配的身份侧。
  assert.equal(index.eventCount, 3)
  assert.equal(index.keyCount, 0)
  assert.deepEqual(index.find({ featureId: 'fid-1', year: 2002, level: 'county' }), [])
  assert.deepEqual(buildEventIdentityIndex(null).find({ featureId: 'fid-1', year: 2002, level: 'county' }), [])
  assert.deepEqual(buildEventIdentityIndex('oops').find({ featureId: 'fid-1', year: 2002, level: 'county' }), [])
  assert.equal(buildEventHref('modern-EVT-2001-010', 2002), '/changes/?view=history&year=2002&id=modern-EVT-2001-010')
  assert.equal(buildEventHref('bad id', 2002), null)
  assert.equal(buildEventHref('modern-EVT-2001-010', 1800), null)
})

test('数据加载器：按需调用、单飞、内存缓存不重复拉取，失败后可重试', async () => {
  let calls = 0
  const requests = []
  const fetchImpl = async (url, init) => {
    calls += 1
    requests.push({ url, init })
    return {
      ok: true,
      status: 200,
      json: async () => ALL_FIXTURES
    }
  }
  const store = createChangesIndexStore({ fetchImpl })
  assert.equal(calls, 0)
  assert.equal(store.peek(), null)

  const [first, second] = await Promise.all([store.load(), store.load()])
  assert.equal(calls, 1)
  const third = await store.load()
  assert.equal(calls, 1)
  assert.equal(first, second)
  assert.equal(first, third)
  assert.equal(store.peek(), first)
  assert.equal(requests[0].url, CHANGES_INDEX_URL)
  assert.deepEqual(requests[0].init, {
    headers: { Accept: 'application/json' },
    cache: 'no-store'
  })
  assert.equal(
    first.find({ featureId: TARGET_EVENT.after.featureId, year: 2002, level: 'county' })[0].id,
    'modern-EVT-2001-010'
  )

  store.reset()
  assert.equal(store.peek(), null)
  await store.load()
  assert.equal(calls, 2)
})

test('数据加载器：HTTP/格式/解析失败会清除在途态并允许重试', async () => {
  let calls = 0
  const failing = createChangesIndexStore({
    fetchImpl: async () => {
      calls += 1
      if (calls === 1) return { ok: false, status: 503, json: async () => [] }
      if (calls === 2) return { ok: true, status: 200, json: async () => ({ not: 'array' }) }
      if (calls === 3) return { ok: true, status: 200, json: async () => { throw new Error('bad json') } }
      return { ok: true, status: 200, json: async () => [TARGET_EVENT] }
    }
  })
  await assert.rejects(failing.load(), /HTTP 503/)
  await assert.rejects(failing.load(), /格式不正确/)
  await assert.rejects(failing.load(), /bad json/)
  const index = await failing.load()
  assert.equal(calls, 4)
  assert.equal(index.find({ featureId: TARGET_EVENT.after.featureId, year: 2002, level: 'county' }).length, 1)
})

const REAL_INDEX = process.env.CTAMAP_CHANGES_INDEX || ''
if (REAL_INDEX) {
  test('真实 2447 事件：目标事件精确命中、同名同码不误配、全量身份自洽', () => {
    const events = JSON.parse(fs.readFileSync(REAL_INDEX, 'utf8'))
    assert.equal(events.length, 2447)
    const index = buildEventIdentityIndex(events)
    assert.equal(index.eventCount, 2447)

    const target = events.find((item) => item.id === 'modern-EVT-2001-010')
    assert.ok(target)
    assert.equal(target.year, 2002)
    assert.equal(target.level, 'county')

    const afterMatches = index.find({
      featureId: target.after.featureId,
      year: 2002,
      level: 'county',
      name: '余杭区',
      code: '330110'
    })
    assert.deepEqual(afterMatches.map((item) => item.id), ['modern-EVT-2001-010'])
    assert.equal(afterMatches[0].href, '/changes/?view=history&year=2002&id=modern-EVT-2001-010')
    assert.deepEqual(afterMatches[0].sides, ['after'])

    const beforeMatches = index.find({
      featureId: target.before.featureId,
      year: 2001,
      level: 'county',
      name: '余杭市',
      code: '330184'
    })
    assert.deepEqual(beforeMatches.map((item) => item.id), ['modern-EVT-2001-010'])
    assert.equal(beforeMatches[0].href, '/changes/?view=history&year=2002&id=modern-EVT-2001-010')
    assert.deepEqual(beforeMatches[0].sides, ['before'])

    // 2022 年事件曾涉及同名同码的“余杭区”，但 featureId/年份不同，绝不能被 2002 年选中带入。
    assert.ok(!afterMatches.some((item) => item.id === 'modern-EVT-2021-014'))
    const split = events.find((item) => item.id === 'modern-EVT-2021-014')
    const splitMatches = index.find({
      featureId: split.before.featureId,
      year: 2021,
      level: 'county',
      name: '余杭区',
      code: '330110'
    })
    assert.deepEqual(splitMatches.map((item) => item.id), ['modern-EVT-2021-014'])

    // 1984 年泰州市快照对应 5 条真实事件（1985 在前、1984 在后），不能只靠名称查。
    const taizhou = index.find({
      featureId: 'fc68e41520ec95a8a9972ae14057e70cdd3a275bbde97b1431bb578cae76e6e6',
      year: 1984,
      level: 'county'
    })
    assert.deepEqual(taizhou.map((item) => item.year), ['1985', '1985', '1984', '1984', '1984'])
    assert.equal(taizhou.length, 5)
    assert.ok(taizhou.every((item) => item.href.startsWith('/changes/?view=history&year=')))

    // 全量核验：每条事件每一侧都能按精确身份找回自身；每个返回项都必须真实命中
    // featureId + year + level（禁止名称/代码兜底），且所有事件至少可达一次。
    const reachable = new Set()
    const byId = new Map(events.map((item) => [item.id, item]))
    for (const event of events) {
      assert.match(event.id, /^[A-Za-z0-9_.:-]{1,120}$/)
      assert.ok(Number.isInteger(event.year) && event.year >= 1949 && event.year <= 2026)
      for (const sideName of ['before', 'after']) {
        const side = event[sideName]
        if (!side) continue
        const feature = { featureId: side.featureId, year: side.year, level: side.level, name: side.name, code: side.code }
        const matches = index.find(feature)
        assert.ok(matches.some((item) => item.id === event.id), `${event.id} ${sideName} 应能找回自身`)
        for (const match of matches) {
          reachable.add(match.id)
          const raw = byId.get(match.id)
          const exact = ['before', 'after'].some((key) => (
            raw[key] &&
            raw[key].featureId === feature.featureId &&
            String(raw[key].year) === String(feature.year) &&
            raw[key].level === feature.level
          ))
          assert.ok(exact, `${event.id} ${sideName} 误配到 ${match.id}`)
          assert.equal(match.href, `/changes/?view=history&year=${raw.year}&id=${raw.id}`)
        }
      }
    }
    assert.equal(reachable.size, 2447)
  })
}
