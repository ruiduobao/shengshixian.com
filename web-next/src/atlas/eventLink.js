/*
 * 年度地图所选要素 ↔ /changes/index.json 历史事件的精确身份匹配。
 *
 * 只使用公开字段：
 *   - 所选要素：featureId / year / level（优先顶层，缺省读公开 properties，绝不修改要素）；
 *   - 事件两侧：before/after 的 featureId / year / level；
 *   - 链接只取事件 id 与事件 year，生成 `/changes/?view=history&year=...&id=...`。
 *
 * 身份规则：side.featureId === feature.featureId 且 side.year === feature.year
 * 且 side.level === feature.level。名称、代码只用于展示，绝不参与匹配，因此
 * 同名但不同 featureId 的要素不会被误配。缺少完整身份的要素不会产生匹配。
 */

export const CHANGES_INDEX_URL = '/changes/index.json'
export const EVENT_YEAR_MIN = 1949
export const EVENT_YEAR_MAX = 2026

const EVENT_ID_RE = /^[A-Za-z0-9_.:-]{1,120}$/
const YEAR_RE = /^\d{4}$/
const LEVELS = new Set(['province', 'prefecture', 'county'])
const PUBLIC_FIELDS = ['featureId', 'year', 'level', 'code', 'name']

function asText(value) {
  if (typeof value === 'string') return value.trim()
  if (typeof value === 'number' && Number.isFinite(value)) return String(value)
  return ''
}

function isObject(value) {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value)
}

function readPublicField(record, field) {
  if (!PUBLIC_FIELDS.includes(field)) return ''
  if (!isObject(record)) return ''
  const direct = record[field]
  if (direct != null && direct !== '') return direct
  const properties = record.properties
  if (isObject(properties) && properties[field] != null) return properties[field]
  return ''
}

export function normalizeYear(value) {
  const text = asText(value)
  if (!YEAR_RE.test(text)) return ''
  const year = Number(text)
  return year >= EVENT_YEAR_MIN && year <= EVENT_YEAR_MAX ? text : ''
}

export function normalizeLevel(value) {
  const level = asText(value).toLowerCase()
  return LEVELS.has(level) ? level : ''
}

/** 只提取精确匹配所需的身份三元组；不完整时返回 null，绝不回退到名称。 */
export function normalizeFeatureIdentity(feature) {
  const featureId = asText(readPublicField(feature, 'featureId'))
  const year = normalizeYear(readPublicField(feature, 'year'))
  const level = normalizeLevel(readPublicField(feature, 'level'))
  if (!featureId || !year || !level) return null
  return Object.freeze({ featureId, year, level })
}

function identityKey(identity) {
  return `${identity.featureId}\u0000${identity.year}\u0000${identity.level}`
}

function sideIdentity(side) {
  if (!isObject(side)) return null
  const featureId = asText(side.featureId)
  const year = normalizeYear(side.year)
  const level = normalizeLevel(side.level)
  if (!featureId || !year || !level) return null
  return { featureId, year, level }
}

export function buildEventHref(id, year) {
  const cleanId = asText(id)
  const cleanYear = normalizeYear(year)
  if (!EVENT_ID_RE.test(cleanId) || !cleanYear) return null
  const params = new URLSearchParams({ view: 'history', year: cleanYear, id: cleanId })
  return `/changes/?${params.toString()}`
}

function eventTitle(event) {
  return asText(event.title) || asText(event.name) || '未命名变更记录'
}

function buildMatch(event, id, year, href, sides) {
  return Object.freeze({
    id,
    year,
    href,
    sides: Object.freeze([...sides]),
    title: eventTitle(event),
    type: asText(event.type),
    name: asText(event.name),
    code: asText(event.code),
    level: normalizeLevel(event.level),
    beforeName: asText(event.beforeName),
    afterName: asText(event.afterName)
  })
}

function compareMatches(a, b) {
  const byYear = Number(b.year) - Number(a.year)
  if (byYear !== 0) return byYear
  if (a.id < b.id) return -1
  if (a.id > b.id) return 1
  return 0
}

/**
 * 把 /changes/index.json 建为按身份索引的只读查询器。
 * 同一条事件若两侧都命中同一身份只保留一条，sides 合并。
 */
export function buildEventIdentityIndex(rawEvents) {
  const buckets = new Map()
  let eventCount = 0
  for (const raw of Array.isArray(rawEvents) ? rawEvents : []) {
    if (!isObject(raw)) continue
    const id = asText(raw.id)
    const year = normalizeYear(raw.year)
    const href = buildEventHref(id, year)
    if (!id || !year || !href) continue
    eventCount += 1

    const sidesByIdentity = new Map()
    for (const sideName of ['before', 'after']) {
      const side = sideIdentity(raw[sideName])
      if (!side) continue
      const key = identityKey(side)
      let sides = sidesByIdentity.get(key)
      if (!sides) {
        sides = []
        sidesByIdentity.set(key, sides)
      }
      if (!sides.includes(sideName)) sides.push(sideName)
    }
    if (!sidesByIdentity.size) continue

    for (const [key, sides] of sidesByIdentity) {
      let bucket = buckets.get(key)
      if (!bucket) {
        bucket = []
        buckets.set(key, bucket)
      }
      const existing = bucket.find((item) => item.id === id)
      if (existing) {
        const merged = new Set([...existing.sides, ...sides])
        const index = bucket.indexOf(existing)
        bucket[index] = buildMatch(raw, id, year, href, [...merged])
      } else {
        bucket.push(buildMatch(raw, id, year, href, sides))
      }
    }
  }

  for (const bucket of buckets.values()) bucket.sort(compareMatches)

  function find(target) {
    const identity = normalizeFeatureIdentity(target)
    if (!identity) return []
    const bucket = buckets.get(identityKey(identity))
    return bucket ? bucket.slice() : []
  }

  return Object.freeze({
    find,
    eventCount,
    keyCount: buckets.size
  })
}

export function findMatchingEvents(rawEvents, feature) {
  return buildEventIdentityIndex(rawEvents).find(feature)
}

function errorMessageFor(status) {
  const code = status == null || status === '' ? '未知' : String(status)
  return `事件索引请求失败（HTTP ${code}）`
}

/**
 * 单飞 + 内存缓存的数据加载器：只有调用 load() 才请求一次；
 * 同一页面生命周期内切换多个选中要素不会重复拉取整份 index.json；
 * 失败时清除在途 Promise，允许用户显式重试。
 * 不读写地图 native/catalog/root 缓存，也不触碰任何根版本状态。
 */
export function createChangesIndexStore(options = {}) {
  const url = typeof options.url === 'string' && options.url ? options.url : CHANGES_INDEX_URL
  const fetchImpl = typeof options.fetchImpl === 'function'
    ? options.fetchImpl
    : (input, init) => fetch(input, init)
  let cached = null
  let pending = null
  let generation = 0

  async function load() {
    if (cached) return cached
    if (pending) return pending
    const requestGeneration = generation
    const task = (async () => {
      const response = await fetchImpl(url, {
        headers: { Accept: 'application/json' },
        cache: 'no-store'
      })
      if (!response || typeof response !== 'object') throw new Error('事件索引请求失败')
      if (!response.ok) throw new Error(errorMessageFor(response.status))
      const data = typeof response.json === 'function' ? await response.json() : response
      if (!Array.isArray(data)) throw new Error('事件索引格式不正确')
      const built = buildEventIdentityIndex(data)
      if (requestGeneration === generation) cached = built
      return built
    })()
    pending = task
    try {
      return await task
    } finally {
      if (pending === task) pending = null
    }
  }

  return {
    load,
    peek: () => cached,
    reset: () => {
      generation += 1
      cached = null
      pending = null
    }
  }
}

// 页面级共享缓存：仅在组件真正选中要素后触发首次加载。
export const sharedChangesIndexStore = createChangesIndexStore()
