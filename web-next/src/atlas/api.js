/*
 * Atlas 数据访问层。
 * 仅依赖真实后端：/api/years、/api/catalog、/api/features、/api/reviews。
 * 所有请求支持外部 AbortSignal；小型 LRU 缓存降低重复年份切换的开销。
 */

const API_BASE = '/api'
const CATALOG_CACHE_MAX = 8
const FEATURE_CACHE_MAX = 2
const LEVELS = ['province', 'prefecture', 'county']

export class ApiError extends Error {
  constructor(message, status = 0) {
    super(message)
    this.name = 'ApiError'
    this.status = status
  }
}

export function isAbortError(error) {
  return Boolean(error && (error.aborted || error.name === 'AbortError'))
}

function abortError() {
  const error = new Error('请求已取消')
  error.name = 'AbortError'
  error.aborted = true
  return error
}

function lruGet(cache, key) {
  if (!cache.has(key)) return undefined
  const value = cache.get(key)
  cache.delete(key)
  cache.set(key, value)
  return value
}

function lruSet(cache, key, value, max) {
  if (cache.has(key)) cache.delete(key)
  cache.set(key, value)
  while (cache.size > max) {
    const oldest = cache.keys().next().value
    cache.delete(oldest)
  }
}

async function requestJson(url, { signal, timeout = 20000 } = {}) {
  if (signal && signal.aborted) throw abortError()

  const controller = new AbortController()
  let timedOut = false
  const timer = setTimeout(() => {
    timedOut = true
    controller.abort()
  }, timeout)
  const onExternalAbort = () => controller.abort()
  if (signal) signal.addEventListener('abort', onExternalAbort, { once: true })

  try {
    let response
    try {
      response = await fetch(url, {
        signal: controller.signal,
        method: 'GET',
        headers: { Accept: 'application/json' },
        credentials: 'same-origin',
        cache: 'no-store'
      })
    } catch (error) {
      if (signal && signal.aborted) throw abortError()
      if (timedOut) throw new ApiError('请求超时，请稍后重试')
      if (error && error.name === 'AbortError') throw abortError()
      throw new ApiError('无法连接数据服务，请稍后重试')
    }

    let body = null
    try {
      body = await response.json()
    } catch (error) {
      if (signal && signal.aborted) throw abortError()
      if (timedOut) throw new ApiError('请求超时，请稍后重试')
      body = null
    }

    if (!response.ok) {
      const message = body && typeof body.error === 'string' && body.error
        ? body.error
        : `数据请求失败（HTTP ${response.status}）`
      throw new ApiError(message, response.status)
    }
    if (!body || typeof body !== 'object') {
      throw new ApiError('数据服务返回了无法解析的内容')
    }
    return body
  } finally {
    clearTimeout(timer)
    if (signal) signal.removeEventListener('abort', onExternalAbort)
  }
}

function normalizeFeature(raw, fallback) {
  if (!raw || raw.type !== 'Feature' || !raw.properties || typeof raw.properties !== 'object') {
    return null
  }
  const p = raw.properties
  const featureId = p.featureId ?? p.feature_id ?? p.id ?? p.code
  if (featureId == null || String(featureId) === '') return null
  const yearValue = Number(p.year)
  return {
    featureId: String(featureId),
    code: p.code == null ? '' : String(p.code),
    name: p.name == null ? '' : String(p.name),
    level: p.level == null ? fallback.level : String(p.level),
    provinceCode: p.provinceCode == null ? '' : String(p.provinceCode),
    provinceName: p.provinceName == null ? '' : String(p.provinceName),
    year: Number.isFinite(yearValue) ? yearValue : fallback.year,
    kind: p.kind == null ? '' : String(p.kind),
    properties: p,
    geometry: raw.geometry && typeof raw.geometry === 'object' ? raw.geometry : null
  }
}

export const FALLBACK_YEARS = Object.freeze(
  Array.from({ length: 2026 - 1949 + 1 }, (_, index) => 1949 + index)
)

const catalogCache = new Map()
const featureCache = new Map()
const REVIEW_CACHE_TTL = 15000
const REVIEW_CACHE_MAX = 4
const reviewCache = new Map()
const sharedTasks = new Map()

function reviewCacheGet(key) {
  const entry = reviewCache.get(key)
  if (!entry) return undefined
  if (Date.now() > entry.expiresAt) {
    reviewCache.delete(key)
    return undefined
  }
  reviewCache.delete(key)
  reviewCache.set(key, entry)
  return entry.value
}

function sharedRequest(key, load, signal) {
  if (signal && signal.aborted) return Promise.reject(abortError())
  let task = sharedTasks.get(key)
  if (!task) {
    const controller = new AbortController()
    task = { controller, subscribers: new Set(), done: false }
    task.promise = Promise.resolve()
      .then(() => load(controller.signal))
      .then(
        (value) => {
          task.done = true
          if (sharedTasks.get(key) === task) sharedTasks.delete(key)
          return value
        },
        (error) => {
          task.done = true
          if (sharedTasks.get(key) === task) sharedTasks.delete(key)
          throw error
        }
      )
    task.promise.catch(() => {})
    sharedTasks.set(key, task)
  }
  return new Promise((resolve, reject) => {
    const subscriber = {}
    const cleanup = () => {
      task.subscribers.delete(subscriber)
      if (signal) signal.removeEventListener('abort', onAbort)
    }
    const onAbort = () => {
      cleanup()
      reject(abortError())
      if (!task.subscribers.size && !task.done) {
        task.controller.abort()
        if (sharedTasks.get(key) === task) sharedTasks.delete(key)
      }
    }
    task.subscribers.add(subscriber)
    if (signal) signal.addEventListener('abort', onAbort, { once: true })
    task.promise.then(
      (value) => {
        if (!task.subscribers.has(subscriber)) return
        cleanup()
        resolve(value)
      },
      (error) => {
        if (!task.subscribers.has(subscriber)) return
        cleanup()
        reject(error)
      }
    )
  })
}

/** GET /api/years -> 排序后的年份数组 */
export async function fetchYears(signal) {
  const data = await requestJson(`${API_BASE}/years`, { signal, timeout: 15000 })
  const raw = Array.isArray(data.years) ? data.years : []
  const years = [...new Set(
    raw
      .map((item) => Number(item))
      .filter((item) => Number.isInteger(item) && item >= 1949 && item <= 2026)
  )].sort((a, b) => a - b)
  if (!years.length) throw new ApiError('年份列表为空')
  return years
}

/** GET /api/catalog?year=YYYY */
export async function fetchCatalog(year, signal) {
  const key = String(year)
  if (signal && signal.aborted) throw abortError()
  const cached = lruGet(catalogCache, key)
  if (cached) return cached

  return sharedRequest(`catalog|${key}`, async (sharedSignal) => {
    const again = lruGet(catalogCache, key)
    if (again) return again
    const data = await requestJson(
      `${API_BASE}/catalog?${new URLSearchParams({ year: key })}`,
      { signal: sharedSignal, timeout: 15000 }
    )
    if (!data || typeof data !== 'object' || !data.levels || typeof data.levels !== 'object') {
      throw new ApiError('目录数据格式不正确')
    }
    const rawSourceYear = Number(data.sourceYear)
    const catalog = {
      year: Number.isFinite(Number(data.year)) ? Number(data.year) : Number(year),
      sourceYear: Number.isFinite(rawSourceYear) ? rawSourceYear : null,
      inherited: Boolean(data.inherited),
      levels: {}
    }
    for (const level of LEVELS) {
      const entries = Array.isArray(data.levels[level]) ? data.levels[level] : []
      catalog.levels[level] = entries
        .filter((entry) => entry && typeof entry === 'object')
        .map((entry) => ({
          code: entry.code == null ? '' : String(entry.code),
          name: entry.name == null ? '' : String(entry.name),
          count: Number.isFinite(Number(entry.count)) ? Number(entry.count) : null,
          bbox: Array.isArray(entry.bbox) && entry.bbox.length === 4 && entry.bbox.every((v) => Number.isFinite(Number(v)))
            ? entry.bbox.map(Number)
            : null
        }))
    }
    lruSet(catalogCache, key, catalog, CATALOG_CACHE_MAX)
    return catalog
  }, signal)
}

/** GET /api/features?year=&level=&province= -> 规范化后的要素数组 */
export async function fetchFeatures({ year, level, province }, signal) {
  const safeYear = String(year)
  const safeLevel = LEVELS.includes(level) ? level : 'province'
  const safeProvince = safeLevel === 'province' ? 'all' : String(province || '')
  if (safeLevel !== 'province' && safeProvince !== 'all' && !/^\d{6}$/.test(safeProvince)) {
    return { year: Number(year), level: safeLevel, province: safeProvince, features: [] }
  }
  const key = `${safeYear}|${safeLevel}|${safeProvince}`
  if (signal && signal.aborted) throw abortError()
  const cached = lruGet(featureCache, key)
  if (cached) return cached

  return sharedRequest(`features|${key}`, async (sharedSignal) => {
    const again = lruGet(featureCache, key)
    if (again) return again
    const data = await requestJson(
      `${API_BASE}/features?${new URLSearchParams({ year: safeYear, level: safeLevel, province: safeProvince })}`,
      { signal: sharedSignal, timeout: 30000 }
    )
    if (!data || data.type !== 'FeatureCollection' || !Array.isArray(data.features)) {
      throw new ApiError('要素数据格式不正确')
    }
    const features = []
    const fallback = { level: safeLevel, year: Number(year) }
    for (const raw of data.features) {
      const feature = normalizeFeature(raw, fallback)
      if (feature) features.push(feature)
    }
    const result = { year: Number(year), level: safeLevel, province: safeProvince, features }
    // 仅在数据规模适中时缓存，避免长期占用内存
    if (features.length <= 4000) lruSet(featureCache, key, result, FEATURE_CACHE_MAX)
    return result
  }, signal)
}

/** GET /api/reviews?status=accepted&year=YYYY -> 已接受修订提案数组 */
export async function fetchReviews(year, signal) {
  const safeYear = String(year)
  if (signal && signal.aborted) throw abortError()
  const cached = reviewCacheGet(safeYear)
  if (cached) return cached
  return sharedRequest(`reviews|${safeYear}`, async (sharedSignal) => {
    const again = reviewCacheGet(safeYear)
    if (again) return again
    const data = await requestJson(
      `${API_BASE}/reviews?${new URLSearchParams({ status: 'accepted', year: safeYear })}`,
      { signal: sharedSignal, timeout: 15000 }
    )
    if (!data || !Array.isArray(data.proposals)) {
      throw new ApiError('协作修订数据格式不正确')
    }
    const proposals = []
    for (const raw of data.proposals) {
      if (!raw || typeof raw !== 'object') continue
      const featureId = raw.featureId ?? raw.targetFeatureId
      if (featureId == null || String(featureId) === '') continue
      if (raw.status && String(raw.status).toLowerCase() !== 'accepted') continue
      proposals.push({
        id: raw.id == null ? `${featureId}-${raw.field ?? ''}-${proposals.length}` : String(raw.id),
        year: Number.isFinite(Number(raw.year)) ? Number(raw.year) : Number(safeYear),
        level: raw.level == null ? '' : String(raw.level),
        province: raw.province == null ? '' : String(raw.province),
        featureId: String(featureId),
        name: raw.name == null ? '' : String(raw.name),
        field: raw.field == null ? '' : String(raw.field),
        oldValue: raw.oldValue,
        newValue: raw.newValue,
        reason: raw.reason == null ? '' : String(raw.reason),
        source: raw.source == null ? '' : String(raw.source),
        status: raw.status == null ? 'accepted' : String(raw.status),
        createdAt: raw.createdAt == null ? '' : String(raw.createdAt),
        geometryVerified: raw.geometryVerified,
        geometryWarning: raw.geometryWarning == null ? '' : String(raw.geometryWarning)
      })
    }
    lruSet(reviewCache, safeYear, { value: proposals, expiresAt: Date.now() + REVIEW_CACHE_TTL }, REVIEW_CACHE_MAX)
    return proposals
  }, signal)
}
