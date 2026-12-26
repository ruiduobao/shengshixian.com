/*
 * Atlas 数据访问层。
 * 仅依赖真实后端：/api/years、/api/catalog、/api/features、
 * /api/native-features、/api/reviews。
 * 所有请求支持外部 AbortSignal；小型 LRU 缓存降低重复年份切换的开销。
 */

import { sanitizePublicMessage } from '../publicErrors.js'

const API_BASE = '/api'
const CATALOG_CACHE_MAX = 8
const FEATURE_CACHE_MAX = 2
// 密集视野可同时持有左右两侧最多各 4 个省级 scope（Compare NATIVE_BATCH_MAX_PROVINCES=4）；
// 12 槽 + 固定 16MiB 总字节预算保留可见与刚离开范围，条目上限不放大总预算。
const NATIVE_CACHE_MAX = 12
// 原始精度要素可能达数十 MB：固定字节预算 + TTL 限制缓存，防止按条数误缓存大对象。
const FEATURE_CACHE_BYTES = 8 * 1024 * 1024
const NATIVE_CACHE_BYTES = 16 * 1024 * 1024
// 原图快照有更新周期；缓存带 TTL，避免长期返回过期的原始精度结果。
const NATIVE_CACHE_TTL = 5 * 60 * 1000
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

// result 体积按节点粗估（避免对数十 MB 原图做 JSON.stringify）；节点过多直接视为不可缓存。
const SIZE_ESTIMATE_NODE_LIMIT = 2_000_000
function sizeOfResult(value, budgetBytes = Number.POSITIVE_INFINITY) {
  let bytes = 0
  let nodes = 0
  const stack = [value]
  while (stack.length) {
    const item = stack.pop()
    nodes += 1
    if (nodes > SIZE_ESTIMATE_NODE_LIMIT) return Number.POSITIVE_INFINITY
    if (item == null) {
      bytes += 4
    } else {
      const type = typeof item
      if (type === 'number') {
        bytes += 8
      } else if (type === 'string') {
        bytes += item.length * 2 + 4
      } else if (type === 'boolean') {
        bytes += 4
      } else if (Array.isArray(item)) {
        bytes += 16
        for (let i = 0; i < item.length; i++) stack.push(item[i])
      } else if (type === 'object') {
        bytes += 16
        for (const key of Object.keys(item)) {
          bytes += key.length * 2 + 4
          stack.push(item[key])
        }
      }
    }
    // Oversized results are refused anyway; stop walking as soon as the
    // estimate exceeds the cache budget instead of visiting up to the node cap.
    if (bytes > budgetBytes) return Number.POSITIVE_INFINITY
  }
  return bytes
}

function cacheTotalBytes(cache) {
  let total = 0
  for (const entry of cache.values()) total += entry.size || 0
  return total
}

function cacheSet(cache, key, result, { max, maxBytes, ttl = 0 } = {}) {
  const size = sizeOfResult(result, maxBytes)
  if (!Number.isFinite(size) || size > maxBytes) return false
  if (cache.has(key)) cache.delete(key)
  cache.set(key, { result, expiresAt: ttl ? Date.now() + ttl : 0, size })
  while (cache.size > max) {
    const oldestKey = cache.keys().next().value
    cache.delete(oldestKey)
  }
  if (cache.size > 1) {
    let total = cacheTotalBytes(cache)
    while (cache.size > 1 && total > maxBytes) {
      const oldestKey = cache.keys().next().value
      const evicted = cache.get(oldestKey)
      cache.delete(oldestKey)
      total -= evicted?.size || 0
    }
  }
  return true
}

function cacheGet(cache, key) {
  if (!cache.has(key)) return undefined
  const entry = cache.get(key)
  if (entry.expiresAt && Date.now() > entry.expiresAt) {
    cache.delete(key)
    return undefined
  }
  cache.delete(key)
  cache.set(key, entry)
  return entry.result
}

async function requestJson(url, { signal, timeout = 20000, cacheMode = 'no-store' } = {}) {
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
        cache: cacheMode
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
    // Abort can win after body parsing but before the caller consumes data.
    if (signal && signal.aborted) throw abortError()

    if (!response.ok) {
      const rawMessage = body && typeof body.error === 'string' ? body.error : ''
      const message = sanitizePublicMessage(rawMessage, `数据请求失败（HTTP ${response.status}）`)
      const error = new ApiError(message, response.status)
      if (body && typeof body.code === 'string' && body.code) error.code = body.code
      throw error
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
  const geometry = raw.geometry && typeof raw.geometry === 'object' ? raw.geometry : null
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
    geometry
  }
}

/*
 * /api/native-features 的几何必须逐字节来自年度原始 GPKG。服务端会对
 * featureId / year / level / province / 层级做校验；客户端回复也必须逐项核对，
 * 否则缺失成员或错误范围不能被当作原图，只能明确降级并提示。
 *
 * 规则：
 * - precision 必须是明确的 'native'；null/空/缺失一律不冒充原图；
 * - featureId、year、level 为必须成员，缺失或与请求不一致即拒绝；
 * - 地级/县级具体省码必须与请求一致；省级要素省码/代码须为有效六位；
 * - 重复 featureId 视为冲突，整体拒绝；
 * - 范围请求（无 featureId）且 native FeatureCollection 合法但 features=[] 是
 *   成功的空范围结果，不视为网络/合同校验失败；单要素查询无命中仍按未找到错误拒绝；
 * - 显式 null 的合法成员（如原始 GPKG 空几何、空属性）按原样保留并给出提示，
 *   但绝不伪造几何或把缺失成员补成“原图”。
 */
const YEAR_MIN = 1949
const YEAR_MAX = 2026
const FEATURE_ID_RE = /^[^\s\x00-\x1f\x7f]{1,256}$/

function hasMember(object, key) {
  return Boolean(object) && Object.prototype.hasOwnProperty.call(object, key)
}

function trimmedText(value) {
  return value == null ? '' : String(value).trim()
}

function validateNativeCollection(data, params) {
  const { year, level, province, featureId } = params
  const issues = []
  const notices = []
  const push = (message) => {
    if (issues.length < 8) issues.push(message)
  }

  if (!data || data.type !== 'FeatureCollection' || !Array.isArray(data.features)) {
    return { features: [], issues: ['原始精度要素数据格式不正确'], notices }
  }
  // 顶层回显成员若存在，必须与请求范围一致（null 视为未回显，不据此冒充）
  if (data.year != null && Number(data.year) !== Number(year)) push('顶层年份与请求不一致')
  if (data.level != null && String(data.level) !== String(level)) push('顶层层级与请求不一致')
  if (data.province != null && String(data.province) !== String(province)) push('顶层范围与请求不一致')
  if (featureId && data.featureId != null && String(data.featureId) !== String(featureId)) {
    push('顶层 featureId 与请求不一致')
  }

  const features = []
  const ids = new Set()
  let nullGeometry = 0
  let nullOptional = 0

  for (let index = 0; index < data.features.length; index++) {
    const raw = data.features[index]
    if (!raw || raw.type !== 'Feature' || !raw.properties || typeof raw.properties !== 'object') {
      push(`第 ${index + 1} 个要素不是标准 Feature`)
      continue
    }
    const p = raw.properties

    // featureId：必需、格式合法、与请求一致且不重复
    const rawId = p.featureId ?? p.feature_id ?? p.id
    if (typeof rawId !== 'string' || rawId.trim() === '') {
      push(`第 ${index + 1} 个要素缺少 featureId`)
      continue
    }
    const fid = rawId.trim()
    if (!FEATURE_ID_RE.test(fid)) {
      push(`第 ${index + 1} 个要素 featureId 格式无效`)
      continue
    }
    if (featureId && fid !== featureId) {
      push(`返回要素 ${fid} 与请求的 featureId 不一致`)
      continue
    }
    if (ids.has(fid)) {
      push(`返回要素 featureId 重复冲突：${fid}`)
      continue
    }
    ids.add(fid)

    // 年度：必需且与请求一致
    if (p.year == null || trimmedText(p.year) === '') {
      push(`要素 ${fid} 缺少年度`)
      continue
    }
    if (Number(p.year) !== Number(year)) {
      push(`要素 ${fid} 年度 ${p.year} 与请求 ${year} 不一致`)
      continue
    }

    // 层级：必需且与请求一致
    if (p.level == null || trimmedText(p.level) === '') {
      push(`要素 ${fid} 缺少层级`)
      continue
    }
    if (String(p.level) !== String(level)) {
      push(`要素 ${fid} 层级 ${p.level} 与请求 ${level} 不一致`)
      continue
    }

    // 省码：优先 provinceCode；为合法 null/空时允许由六位 code 推导（并提示）
    const directCode = trimmedText(p.provinceCode)
    const codeText = trimmedText(p.code)
    let provinceCode = /^\d{6}$/.test(directCode) ? directCode : ''
    if (directCode && !provinceCode) {
      push(`要素 ${fid} 省码格式无效`)
      continue
    }
    if (!provinceCode && /^\d{6}$/.test(codeText)) {
      provinceCode = level === 'province' ? codeText : `${codeText.slice(0, 2)}0000`
    }
    if (!provinceCode) {
      push(`要素 ${fid} 缺少有效省码`)
      continue
    }
    if (province !== 'all' && provinceCode !== String(province)) {
      push(`要素 ${fid} 不在请求的省份范围 ${province} 内`)
      continue
    }
    if (level === 'province' && /^\d{6}$/.test(codeText) && provinceCode !== codeText) {
      push(`要素 ${fid} 省码与省级代码不一致`)
      continue
    }
    if (!directCode) nullOptional += 1

    // 合法 null/空的可选属性保留原样并计数提示
    for (const key of ['code', 'name', 'kind', 'provinceName']) {
      if (p[key] == null || trimmedText(p[key]) === '') nullOptional += 1
    }

    // 几何：缺失成员（无该键）不算原图；显式 null 为原始空几何，保留并提示
    if (!hasMember(raw, 'geometry')) {
      push(`要素 ${fid} 缺少几何成员`)
      continue
    }
    if (raw.geometry === null) {
      nullGeometry += 1
    } else if (
      typeof raw.geometry !== 'object' ||
      (raw.geometry.type !== 'Polygon' && raw.geometry.type !== 'MultiPolygon') ||
      !Array.isArray(raw.geometry.coordinates)
    ) {
      push(`要素 ${fid} 几何类型或坐标不是原始面几何`)
      continue
    }

    const feature = normalizeFeature(raw, { level, year: Number(year) })
    if (!feature) {
      push(`要素 ${fid} 无法规范化`)
      continue
    }
    features.push(feature)
  }

  if (featureId && features.length > 1) push('单要素请求返回了多个要素')
  // 无 featureId 的合法空范围属于成功结果（features=[]），不能伪装成校验失败；
  // 单要素查询无命中仍保持未找到错误语义。
  if (!features.length && !issues.length && featureId) {
    push(`未找到请求的原始精度要素 ${featureId}`)
  }
  if (nullGeometry) {
    notices.push(`${nullGeometry} 个要素无几何（原始 GPKG 空几何，按原样保留为 null，未补面）`)
  }
  if (nullOptional) notices.push(`${nullOptional} 个属性值为空或缺失（合法 null，按原样保留）`)
  return { features, issues, notices }
}

export const FALLBACK_YEARS = Object.freeze(
  Array.from({ length: 2026 - 1949 + 1 }, (_, index) => 1949 + index)
)

// 已审协作修订叠加报告（服务端 reviewedOverlay）：保留 applied/status/count 供 Atlas/Compare/导出判断
const OVERLAY_STATUSES = ['none', 'applied', 'legacy', 'conflict']
function normalizeReviewedOverlay(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    return { applied: false, status: 'none', count: 0, scopeCount: 0 }
  }
  const status = OVERLAY_STATUSES.includes(String(raw.status)) ? String(raw.status) : 'none'
  const toCount = (value) => {
    const number = Number(value)
    return Number.isFinite(number) && number > 0 ? Math.trunc(number) : 0
  }
  const report = {
    applied: Boolean(raw.applied) && status === 'applied',
    status,
    count: toCount(raw.count),
    scopeCount: toCount(raw.scopeCount)
  }
  if (raw.legacySource != null && String(raw.legacySource) !== '') {
    report.legacySource = String(raw.legacySource)
  }
  return report
}

// 仅名录（catalogueOnlyIds）：只有名录/属性、边界待核，默认不当作真实边界绘制
function normalizeCatalogueOnlyIds(raw) {
  if (!Array.isArray(raw)) return []
  const seen = new Set()
  const out = []
  for (const item of raw) {
    if (typeof item !== 'string') continue
    const id = item.trim()
    if (!id || seen.has(id)) continue
    seen.add(id)
    out.push(id)
  }
  return out
}

const catalogCache = new Map()
const featureCache = new Map()
const nativeFeatureCache = new Map()
// Short-lived verified native level-count cache keyed by rootVersion|year so
// root changes can never reuse another root's counts (cleared on root change).
const nativeLevelCountsCache = new Map()
const NATIVE_LEVEL_COUNTS_CACHE_MAX = 8
const REVIEW_CACHE_TTL = 15000
const REVIEW_CACHE_MAX = 4
const reviewCache = new Map()
const sharedTasks = new Map()
// Overlay/privacy boundary: set from /api/native-features-meta before reads.
// Cache and in-flight task keys include this root version so old/new roots
// sharing identical year/level/province keys never reuse each other's data.
let nativeRootVersion = ''
const NATIVE_META_URL = `${API_BASE}/native-features-meta`
// Short window to coalesce identical meta reads from concurrent views
// (Atlas/Compare); expiry forces a fresh root-version check.
const NATIVE_META_CACHE_TTL = 2000
let nativeMetaCache = null
// Track whether the 2s meta TTL has actually expired after a real prepare, so
// explicit-root callers that never used meta keep their legacy behavior while
// stale second-level feature cache entries cannot bypass a post-TTL meta check.
let nativeMetaEverPrepared = false
let nativeMetaExpired = false
// Monotonic epoch for root binding + meta cache state. External setNativeRootVersion,
// drift invalidation, and meta commits advance it, so a late meta response from an
// older epoch can never rebind the current root or overwrite the valid cache.
let nativeMetaEpoch = 0
// Set when a response/drift rejects the bound root while the server may have
// moved to another root. The next normal counts read re-prepares through the
// shared meta cache/epoch and adopts the server's validated root.
let nativeLevelCountsNeedsRootRefresh = false
function pruneNativeFeatureCacheForRoot(rootVersion = '') {
  const prefix = rootVersion ? `${rootVersion}|` : ''
  for (const key of [...nativeFeatureCache.keys()]) {
    if (!prefix || !key.startsWith(prefix)) nativeFeatureCache.delete(key)
  }
}

export function setNativeRootVersion(versionId) {
  const next = versionId == null ? '' : String(versionId).trim()
  if (next !== nativeRootVersion) {
    nativeRootVersion = next
    // An external binding change makes any short-lived meta snapshot suspect.
    nativeMetaCache = null
    nativeMetaExpired = nativeMetaEverPrepared
    nativeLevelCountsCache.clear()
    nativeLevelCountsNeedsRootRefresh = false
    nativeMetaEpoch += 1
    // Never retain feature-cache residue for a root that is no longer bound.
    pruneNativeFeatureCacheForRoot(next)
  }
}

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

function sharedRequest(key, load, signal, onProgress) {
  if (signal && signal.aborted) return Promise.reject(abortError())
  let task = sharedTasks.get(key)
  if (!task) {
    const controller = new AbortController()
    task = { controller, subscribers: new Set(), done: false }
    const emitProgress = (value) => {
      for (const current of [...task.subscribers]) {
        if (typeof current.onProgress !== 'function') continue
        try { current.onProgress(value) } catch { /* progress callbacks are best-effort */ }
      }
    }
    task.promise = Promise.resolve()
      .then(() => load(controller.signal, emitProgress))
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
    const subscriber = { onProgress: typeof onProgress === 'function' ? onProgress : null }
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

function copyNativeArrayFields(source, target, keys) {
  for (const key of keys) {
    if (Array.isArray(source[key])) target[key] = source[key].slice()
  }
  return target
}

function sanitizeNativeCoverage(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  return copyNativeArrayFields(raw, {
    mode: raw.mode == null ? '' : String(raw.mode),
    complete: raw.complete === true,
    fullCoverage: raw.fullCoverage === true,
    notNationwide: raw.notNationwide === true
  }, ['years', 'levels', 'provinces', 'scopeIds', 'unsupported', 'completeScopeIds'])
}

export function nativeAvailableYears(meta) {
  if (!meta || meta.fullCoverage !== false || meta.partial !== true) return []
  const coverage = meta.coverage && typeof meta.coverage === 'object' ? meta.coverage : null
  const raw = coverage && Array.isArray(coverage.years) ? coverage.years : []
  return [...new Set(raw.map(Number).filter((year) =>
    Number.isInteger(year) && year >= YEAR_MIN && year <= YEAR_MAX))].sort((a, b) => a - b)
}

// Partial roots may serve a nationwide province=all response only when the
// contract explicitly attests that exact year/province/all scope as complete.
export function nativeAllowsCompleteScopeAll(meta, year, level, province = 'all') {
  if (!meta || meta.fullCoverage === true) return true
  if (meta.partial !== true || String(province) !== 'all' || String(level) !== 'province') return false
  const coverage = meta.coverage && typeof meta.coverage === 'object' ? meta.coverage : {}
  const complete = Array.isArray(coverage.completeScopeIds) ? coverage.completeScopeIds : []
  const y = Number(year)
  return Number.isInteger(y) && complete.includes(`${y}/province/all`)
}

function sanitizeNativeOverlay(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  return copyNativeArrayFields(raw, {
    kind: raw.kind == null ? '' : String(raw.kind),
    notNationwide: raw.notNationwide === true
  }, ['years', 'levels'])
}

function validateNativeMeta(payload) {
  if (!payload || typeof payload !== 'object' || Array.isArray(payload) || payload.ok !== true) {
    throw new ApiError('原精度要素根元数据无效：缺少 ok=true 或根版本锁')
  }
  const rootVersion = typeof payload.rootVersion === 'string' ? payload.rootVersion.trim() : ''
  if (!rootVersion) throw new ApiError('原精度要素根元数据无效：缺少 rootVersion')
  if (typeof payload.fullCoverage !== 'boolean') {
    throw new ApiError('原精度要素根元数据无效：缺少完整覆盖标记')
  }
  const partial = payload.partial === true
  if (payload.fullCoverage === true && partial) {
    throw new ApiError('原精度要素根元数据无效：完整与局部覆盖标记矛盾')
  }
  if (payload.fullCoverage === false && !partial) {
    throw new ApiError('原精度要素根元数据无效：局部覆盖缺少 partial 标记')
  }
  const previewOnly = payload.previewOnly === true
  if (previewOnly && payload.fullCoverage === true) {
    throw new ApiError('原精度要素根元数据无效：预览根不得声明完整覆盖')
  }
  const coverage = sanitizeNativeCoverage(payload.coverage)
  if (payload.fullCoverage === false) {
    if (!coverage) throw new ApiError('原精度要素根元数据无效：局部覆盖缺少 coverage')
    if (coverage.complete === true || coverage.fullCoverage === true || coverage.notNationwide === false) {
      throw new ApiError('原精度要素根元数据无效：局部覆盖标记矛盾')
    }
  } else if (coverage && (coverage.complete === false || coverage.fullCoverage === false)) {
    throw new ApiError('原精度要素根元数据无效：完整覆盖与 coverage 标记矛盾')
  }
  // Sanitized meta only: never retain baselineDependency (incl. baselineDependency.root).
  return {
    ok: true,
    rootVersion,
    scope: payload.scope == null ? '' : String(payload.scope),
    fullCoverage: payload.fullCoverage,
    partial,
    previewOnly,
    coverage,
    overlay: sanitizeNativeOverlay(payload.overlay)
  }
}

function cloneNativeMetaBranch(branch) {
  if (!branch || typeof branch !== 'object') return null
  const out = {}
  for (const [key, value] of Object.entries(branch)) {
    out[key] = Array.isArray(value) ? value.slice() : value
  }
  return out
}

function cloneNativeMeta(meta) {
  if (!meta) return meta
  return {
    ...meta,
    coverage: cloneNativeMetaBranch(meta.coverage),
    overlay: cloneNativeMetaBranch(meta.overlay)
  }
}

function nativeMetaCacheGet() {
  if (!nativeMetaCache) return null
  if (Date.now() >= nativeMetaCache.expiresAt) {
    nativeMetaCache = null
    nativeMetaExpired = true
    return null
  }
  return nativeMetaCache.meta
}

function invalidateStaleNativeMeta(observedRootVersion = '') {
  // A stale response proves the bound epoch may no longer describe the server.
  // Mark counts for one controlled meta refresh on the next normal read.
  nativeLevelCountsNeedsRootRefresh = true
  // The observed root (or an unverifiable root) invalidates old-root feature
  // cache residue; root-key filtering also keeps a newer verified root intact.
  pruneNativeFeatureCacheForRoot(observedRootVersion)
  if (nativeMetaCache && observedRootVersion && nativeMetaCache.meta.rootVersion === observedRootVersion) {
    return
  }
  nativeMetaCache = null
  nativeMetaExpired = nativeMetaEverPrepared
  nativeLevelCountsCache.clear()
  nativeMetaEpoch += 1
}

function apiErrorWithCode(message, code) {
  const error = new ApiError(message)
  error.code = code
  return error
}

function staleNativeMetaError() {
  return apiErrorWithCode('原精度要素根版本在准备期间已变化，请重新获取根元数据', 'stale_root_version')
}

// An explicit rootVersion that disagrees with the short-lived meta snapshot
// could be a newer override (cached meta was stale) or a stale caller (the
// explicit root is old). Drop the snapshot and revalidate against the server
// before using either the old-root cache or the network response.
async function refreshNativeMetaForExplicitRoot(signal) {
  if (signal && signal.aborted) throw abortError()
  if (nativeMetaCache) {
    nativeMetaCache = null
    nativeMetaExpired = nativeMetaEverPrepared
  }
  return prepareNativeFeatures(signal)
}

/**
 * Shared native root-meta preparation contract (Atlas / Compare / Editor-compatible callers):
 * 1) GET /api/native-features-meta; validate ok/rootVersion/fullCoverage/partial/previewOnly/coverage.
 * 2) Bind the validated rootVersion via setNativeRootVersion on success.
 * 3) Return a fresh sanitized meta object whose rootVersion is the validated value:
 *    { ok, rootVersion, scope, fullCoverage, partial, previewOnly, coverage, overlay }.
 * 4) Coalesce concurrent identical reads via sharedRequest for a short TTL; one cancelled
 *    subscriber never aborts the shared task while another subscriber remains. Expired reads
 *    (or cache invalidation after root drift) refetch.
 * Callers should pass meta.rootVersion explicitly as fetchNativeFeatures({ ..., rootVersion }).
 */
export async function prepareNativeFeatures(signal) {
  if (signal && signal.aborted) throw abortError()
  const cached = nativeMetaCacheGet()
  if (cached) return cloneNativeMeta(cached)
  // Snapshot epoch + bound version synchronously at call time. Keying the shared
  // task by epoch prevents a call issued after a root change from joining an
  // obsolete in-flight meta read.
  const observedEpoch = nativeMetaEpoch
  const observedBinding = nativeRootVersion
  const assertCurrent = (sharedSignal) => {
    if (sharedSignal && sharedSignal.aborted) throw abortError()
    if (nativeMetaEpoch !== observedEpoch || nativeRootVersion !== observedBinding) {
      throw staleNativeMetaError()
    }
  }
  const meta = await sharedRequest(`native-features-meta|${observedEpoch}`, async (sharedSignal) => {
    assertCurrent(sharedSignal)
    const again = nativeMetaCacheGet()
    if (again) return again
    const data = await requestJson(NATIVE_META_URL, { signal: sharedSignal, timeout: 15000 })
    assertCurrent(sharedSignal)
    const validated = validateNativeMeta(data)
    assertCurrent(sharedSignal)
    if (validated.rootVersion !== nativeRootVersion) {
      setNativeRootVersion(validated.rootVersion)
    }
    nativeMetaCache = { meta: validated, expiresAt: Date.now() + NATIVE_META_CACHE_TTL }
    nativeMetaEverPrepared = true
    nativeMetaExpired = false
    // Advance epoch on commit so any older same-epoch task (e.g. one detached by
    // a last-subscriber abort) cannot write afterwards.
    nativeMetaEpoch += 1
    return validated
  }, signal)
  return cloneNativeMeta(meta)
}

/**
 * Combined optimistic root preparation for discovery-heavy first screens:
 * GET /api/native-features-meta?year=YYYY&level=province returns the same root
 * contract as the unscoped endpoint plus additive level counts. Validating and
 * binding through the exact same root pin/contract rules lets Atlas/Home avoid
 * an unscoped meta request followed by a scoped counts request; counts are
 * best-effort and never weaken or block the validated root contract.
 */
export async function prepareNativeMetaAndCounts(year, signal) {
  const requestedYear = Number(year)
  if (!Number.isInteger(requestedYear) || requestedYear < YEAR_MIN || requestedYear > YEAR_MAX) {
    throw new ApiError('年份参数无效：必须是 1949–2026 的四位年份')
  }
  if (signal && signal.aborted) throw abortError()
  const cachedMeta = nativeMetaCacheGet()
  if (cachedMeta) {
    const cachedCounts = nativeLevelCountsCacheGet(`${cachedMeta.rootVersion}|${requestedYear}`)
    if (cachedCounts) {
      return { meta: cloneNativeMeta(cachedMeta), counts: cloneNativeLevelCounts(cachedCounts) }
    }
  }
  // Snapshot epoch + bound version synchronously at call time. Keying the shared
  // task by epoch+year prevents a call issued after a root change from joining
  // an obsolete in-flight scoped read.
  const observedEpoch = nativeMetaEpoch
  const observedBinding = nativeRootVersion
  const assertCurrent = (sharedSignal) => {
    if (sharedSignal && sharedSignal.aborted) throw abortError()
    if (nativeMetaEpoch !== observedEpoch || nativeRootVersion !== observedBinding) {
      throw staleNativeMetaError()
    }
  }
  const loaded = await sharedRequest(`native-features-meta|${observedEpoch}|${requestedYear}`, async (sharedSignal) => {
    assertCurrent(sharedSignal)
    const again = nativeMetaCacheGet()
    if (again) {
      const againCounts = nativeLevelCountsCacheGet(`${again.rootVersion}|${requestedYear}`)
      if (againCounts) return { meta: again, counts: againCounts }
    }
    const query = new URLSearchParams({ year: String(requestedYear), level: 'province' })
    const data = await requestJson(`${NATIVE_META_URL}?${query}`, { signal: sharedSignal, timeout: 15000 })
    assertCurrent(sharedSignal)
    const validated = validateNativeMeta(data)
    assertCurrent(sharedSignal)
    // Additive counts are best-effort: an invalid count block never weakens or
    // blocks the validated root contract; callers may retry counts alone.
    let counts = null
    try {
      counts = validateNativeLevelCounts(data, requestedYear, validated.rootVersion)
    } catch {
      counts = null
    }
    if (validated.rootVersion !== nativeRootVersion) {
      setNativeRootVersion(validated.rootVersion)
    }
    nativeMetaCache = { meta: validated, expiresAt: Date.now() + NATIVE_META_CACHE_TTL }
    nativeMetaEverPrepared = true
    nativeMetaExpired = false
    if (counts) nativeLevelCountsCacheSet(`${validated.rootVersion}|${requestedYear}`, counts)
    // Advance epoch on commit so any older same-epoch task cannot write afterwards.
    nativeMetaEpoch += 1
    return { meta: validated, counts }
  }, signal)
  return {
    meta: cloneNativeMeta(loaded.meta),
    counts: loaded.counts ? cloneNativeLevelCounts(loaded.counts) : null
  }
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

function nativeLevelCountsCacheGet(key) {
  const entry = lruGet(nativeLevelCountsCache, key)
  if (!entry) return null
  if (Date.now() >= entry.expiresAt) {
    nativeLevelCountsCache.delete(key)
    return null
  }
  return entry.value
}

function nativeLevelCountsCacheSet(key, value) {
  lruSet(nativeLevelCountsCache, key, {
    value,
    expiresAt: Date.now() + NATIVE_META_CACHE_TTL
  }, NATIVE_LEVEL_COUNTS_CACHE_MAX)
}

function sanitizeNativeCountGroup(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const out = {}
  for (const level of LEVELS) {
    if (!Number.isSafeInteger(raw[level]) || raw[level] < 0) return null
    out[level] = raw[level]
  }
  const total = out.province + out.prefecture + out.county
  if (raw.total != null && raw.total !== total) return null
  out.total = total
  return out
}

function cloneNativeLevelCounts(counts) {
  if (!counts) return counts
  return {
    ...counts,
    catalogueOnly: counts.catalogueOnly ? { ...counts.catalogueOnly } : null,
    scope000000: counts.scope000000 ? { ...counts.scope000000 } : null
  }
}

function validateNativeLevelCounts(payload, year, expectedRootVersion) {
  if (!payload || typeof payload !== 'object' || Array.isArray(payload) || payload.ok !== true) {
    throw new ApiError('原精度要素计数元数据无效：缺少 ok=true')
  }
  const rootVersion = typeof payload.rootVersion === 'string' ? payload.rootVersion.trim() : ''
  if (!rootVersion) throw new ApiError('原精度要素计数元数据无效：缺少 rootVersion')
  if (expectedRootVersion && rootVersion !== expectedRootVersion) {
    invalidateStaleNativeMeta(rootVersion)
    throw apiErrorWithCode('原精度要素计数版本与当前根不一致', 'stale_root_version')
  }
  const lc = payload.levelCounts
  if (!lc || typeof lc !== 'object' || Array.isArray(lc) || Number(lc.year) !== Number(year)) {
    throw new ApiError('原精度要素计数元数据无效：年份或计数结构不正确')
  }
  const counts = {}
  for (const level of LEVELS) {
    if (!Number.isSafeInteger(lc[level]) || lc[level] < 0) {
      throw new ApiError('原精度要素计数元数据无效：缺少有效层级计数')
    }
    counts[level] = lc[level]
  }
  const total = counts.province + counts.prefecture + counts.county
  if (lc.total != null && lc.total !== total) {
    throw new ApiError('原精度要素计数元数据无效：层级计数合计不一致')
  }
  return {
    ok: true,
    year: Number(year),
    rootVersion,
    province: counts.province,
    prefecture: counts.prefecture,
    county: counts.county,
    total,
    catalogueOnly: sanitizeNativeCountGroup(payload.catalogueOnly),
    scope000000: sanitizeNativeCountGroup(payload.scope000000)
  }
}

/**
 * GET /api/native-features-meta?year=YYYY&level=province -> additive native
 * record counts from the root/year-locked native year index.
 *
 * Binds through the existing native root lock (prepareNativeFeatures when no
 * root is bound yet), coalesces concurrent reads with sharedRequest, honors
 * subscriber AbortSignals, and caches briefly keyed by rootVersion|year so a
 * root or year switch cannot leak stale counts. No geometry is fetched.
 */
export async function fetchNativeLevelCounts(year, signal) {
  const requestedYear = Number(year)
  if (!Number.isInteger(requestedYear) || requestedYear < YEAR_MIN || requestedYear > YEAR_MAX) {
    throw new ApiError('年份参数无效：必须是 1949–2026 的四位年份')
  }
  if (signal && signal.aborted) throw abortError()
  let rootVersion = String(nativeRootVersion || '').trim()
  if (!rootVersion) {
    if (signal && signal.aborted) throw abortError()
    // No root is bound yet: request the scoped meta+counter payload once so the
    // same root pin/contract validation also supplies the counts (Home/Atlas).
    // If that optimistic request fails, fall back to the original unscoped
    // prepare path so root binding and error semantics stay unchanged.
    try {
      const combined = await prepareNativeMetaAndCounts(requestedYear, signal)
      const combinedRoot = String(combined?.meta?.rootVersion || '').trim()
      if (!combinedRoot) throw new ApiError('原精度要素根元数据无效：缺少 rootVersion')
      rootVersion = combinedRoot
      nativeLevelCountsNeedsRootRefresh = false
      if (combined.counts) return cloneNativeLevelCounts(combined.counts)
    } catch (error) {
      if (isAbortError(error) || error?.code === 'stale_root_version') throw error
      const meta = await prepareNativeFeatures(signal)
      const metaRoot = String(meta?.rootVersion || '').trim()
      if (!metaRoot) throw new ApiError('原精度要素根元数据无效：缺少 rootVersion')
      if (String(nativeRootVersion || '').trim() !== metaRoot) setNativeRootVersion(metaRoot)
      rootVersion = metaRoot
      nativeLevelCountsNeedsRootRefresh = false
      if (Number(error?.status) === 404 || error?.code === 'not_found') throw error
    }
  }
  if (!rootVersion || nativeLevelCountsNeedsRootRefresh) {
    if (signal && signal.aborted) throw abortError()
    const meta = await prepareNativeFeatures(signal)
    const metaRoot = String(meta?.rootVersion || '').trim()
    if (!metaRoot) throw new ApiError('原精度要素根元数据无效：缺少 rootVersion')
    // prepare normally binds on network commit; also cover a cached prepare
    // that already holds the server's validated root from the shared TTL cache.
    if (String(nativeRootVersion || '').trim() !== metaRoot) setNativeRootVersion(metaRoot)
    rootVersion = metaRoot
    nativeLevelCountsNeedsRootRefresh = false
  }
  const key = `${rootVersion}|${requestedYear}`
  const cached = nativeLevelCountsCacheGet(key)
  if (cached) return cloneNativeLevelCounts(cached)
  const observedEpoch = nativeMetaEpoch
  const observedBinding = nativeRootVersion
  const assertCurrent = (sharedSignal) => {
    if (sharedSignal && sharedSignal.aborted) throw abortError()
    if (nativeMetaEpoch !== observedEpoch || nativeRootVersion !== observedBinding) {
      throw staleNativeMetaError()
    }
  }
  const loaded = await sharedRequest(`native-level-counts|${key}`, async (sharedSignal) => {
    assertCurrent(sharedSignal)
    const again = nativeLevelCountsCacheGet(key)
    if (again) return again
    const query = new URLSearchParams({ year: String(requestedYear), level: 'province' })
    const data = await requestJson(`${NATIVE_META_URL}?${query}`, { signal: sharedSignal, timeout: 15000 })
    assertCurrent(sharedSignal)
    const validated = validateNativeLevelCounts(data, requestedYear, rootVersion)
    assertCurrent(sharedSignal)
    nativeLevelCountsCacheSet(key, validated)
    return validated
  }, signal)
  return cloneNativeLevelCounts(loaded)
}

/** GET /api/features?year=&level=&province= -> 规范化后的要素数组 */
export async function fetchFeatures({ year, level, province }, signal) {
  const safeYear = String(year)
  const safeLevel = LEVELS.includes(level) ? level : 'province'
  const safeProvince = safeLevel === 'province' ? 'all' : String(province || '')
  if (safeLevel !== 'province' && safeProvince !== 'all' && !/^\d{6}$/.test(safeProvince)) {
    return { year: Number(year), level: safeLevel, province: safeProvince, features: [], precision: '' }
  }
  const key = `${safeYear}|${safeLevel}|${safeProvince}`
  if (signal && signal.aborted) throw abortError()
  const cached = cacheGet(featureCache, key)
  if (cached) return cached

  return sharedRequest(`features|${key}`, async (sharedSignal) => {
    const again = cacheGet(featureCache, key)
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
    const precision = data.precision == null ? '' : String(data.precision)
    const result = { year: Number(year), level: safeLevel, province: safeProvince, features, precision }
    // 按字节与 TTL 限制，避免按条数误缓存数十 MB 结果
    cacheSet(featureCache, key, result, {
      max: FEATURE_CACHE_MAX,
      maxBytes: FEATURE_CACHE_BYTES,
      ttl: NATIVE_CACHE_TTL
    })
    return result
  }, signal)
}

/*
 * 静态概览（/overview/{year}/{level}.json，ctamap.overview.v1）：
 * - 由 tools/overview/build_overview.py 预生成，Pages 静态直出，不经 worker；
 * - precision 恒为 'overview'，绝不冒充 native；不用于导出/下载/审查提交；
 * - 供首页与 Atlas 全国/低缩放先出图，放大或选省后由 fetchNativeFeatures 替换；
 * - 存在性以 /overview/index.json 的 files（键 "<year>/<level>"）判断，
 *   缺失即返回 null，调用方回退 native/提示，绝不把 404 当空数据。
 */
const OVERVIEW_BASE = '/overview'
const OVERVIEW_INDEX_URL = `${OVERVIEW_BASE}/index.json`
const OVERVIEW_INDEX_TTL = 10 * 60 * 1000
const OVERVIEW_CACHE_MAX = 4
const OVERVIEW_CACHE_BYTES = 12 * 1024 * 1024
const OVERVIEW_TTL = 30 * 60 * 1000
const overviewFileCache = new Map()
let overviewIndexCache = null

export function isOverviewLevel(level) {
  return LEVELS.includes(String(level || ''))
}

/**
 * GET /overview/index.json -> { years, levels, coverage, files }
 * 供调用方判断某年某层是否存在，避免 404。返回 null 表示索引不可用。
 */
export async function fetchOverviewIndex(signal) {
  if (signal && signal.aborted) throw abortError()
  if (overviewIndexCache && Date.now() < overviewIndexCache.expiresAt) {
    return overviewIndexCache.value
  }
  let data
  try {
    data = await requestJson(OVERVIEW_INDEX_URL, {
      signal,
      timeout: 10000,
      cacheMode: 'default'
    })
  } catch (error) {
    if (isAbortError(error)) throw error
    return null
  }
  if (!data || typeof data !== 'object' || String(data.schema || '') !== 'ctamap.overview-index.v1') {
    return null
  }
  const files = data.files && typeof data.files === 'object' && !Array.isArray(data.files) ? data.files : {}
  const coverage = data.coverage && typeof data.coverage === 'object' && !Array.isArray(data.coverage)
    ? data.coverage : {}
  const value = {
    years: Array.isArray(data.years) ? data.years.map(Number).filter(Number.isInteger) : [],
    coverage,
    files,
    has(year, level) {
      return Object.prototype.hasOwnProperty.call(files, `${Number(year)}/${String(level)}`)
    }
  }
  overviewIndexCache = { value, expiresAt: Date.now() + OVERVIEW_INDEX_TTL }
  return value
}

function overviewKey(year, level) {
  return `${Number(year)}|${String(level)}`
}

function normalizeOverviewFeature(raw, fallback) {
  if (!raw || raw.type !== 'Feature' || !raw.properties || typeof raw.properties !== 'object') return null
  const p = raw.properties
  const featureId = p.featureId ?? p.feature_id ?? p.code
  if (featureId == null || String(featureId) === '') return null
  const yearValue = Number(p.year)
  const geometry = raw.geometry && typeof raw.geometry === 'object'
    && (raw.geometry.type === 'Polygon' || raw.geometry.type === 'MultiPolygon')
    && Array.isArray(raw.geometry.coordinates)
    ? raw.geometry
    : null
  // 概览几何不可用不算原图；保留 null 让调用方按“无几何”处理，绝不补面。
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
    geometry
  }
}

/**
 * GET /overview/{year}/{level}.json -> 概览 FeatureCollection（precision: 'overview'）。
 * - 校验 schema/precision/year/level；不合规则抛 ApiError（不降级成 native）；
 * - 文件不存在（索引无该键或 404）返回 null，调用方据此回退 native 或提示；
 * - 内存 LRU + 协作请求合并，避免跨层/重复解析。
 * 返回 { year, level, features, precision: 'overview', featureCount }。
 */
export async function fetchOverview(year, level, signal, options = {}) {
  const requestedYear = Number(year)
  const safeLevel = String(level || '')
  if (!Number.isInteger(requestedYear) || requestedYear < YEAR_MIN || requestedYear > YEAR_MAX) {
    throw new ApiError('年份参数无效：必须是 1949–2026 的四位年份')
  }
  if (!isOverviewLevel(safeLevel)) throw new ApiError('概览层级参数无效')
  if (signal && signal.aborted) throw abortError()
  const key = overviewKey(requestedYear, safeLevel)
  const cached = cacheGet(overviewFileCache, key)
  if (cached) return cached
  const skipIndexCheck = options.skipIndexCheck === true
  const encodedPath = `${OVERVIEW_BASE}/${requestedYear}/${safeLevel}.json`
  return sharedRequest(`overview|${key}`, async (sharedSignal) => {
    const again = cacheGet(overviewFileCache, key)
    if (again) return again
    let data
    try {
      data = await requestJson(encodedPath, { signal: sharedSignal, timeout: 20000, cacheMode: 'default' })
    } catch (error) {
      if (isAbortError(error)) throw error
      const status = Number(error?.status)
      // 404 = 该年该层没有静态概览：返回 null 让调用方回退，不当失败。
      if (status === 404 && !skipIndexCheck) {
        const index = await fetchOverviewIndex(sharedSignal)
        if (!index || !index.has(requestedYear, safeLevel)) return null
      }
      throw error
    }
    if (!data || typeof data !== 'object' || String(data.schema || '') !== 'ctamap.overview.v1') {
      throw new ApiError('概览数据格式不正确')
    }
    if (String(data.precision || '').trim().toLowerCase() !== 'overview') {
      throw new ApiError('概览数据精度标记不正确')
    }
    if (Number(data.year) !== requestedYear || String(data.level) !== safeLevel) {
      throw new ApiError('概览数据年份或层级与请求不一致')
    }
    if (!Array.isArray(data.features)) throw new ApiError('概览数据格式不正确')
    const features = []
    for (const raw of data.features) {
      const feature = normalizeOverviewFeature(raw, { level: safeLevel, year: requestedYear })
      if (feature) features.push(feature)
    }
    const result = {
      year: requestedYear,
      level: safeLevel,
      features,
      precision: 'overview',
      featureCount: features.length
    }
    cacheSet(overviewFileCache, key, result, {
      max: OVERVIEW_CACHE_MAX,
      maxBytes: OVERVIEW_CACHE_BYTES,
      ttl: OVERVIEW_TTL
    })
    return result
  }, signal)
}

/** 仅供测试/诊断：清空概览内存缓存。 */
export function clearOverviewCache() {
  overviewFileCache.clear()
  overviewIndexCache = null
}

/**
 * GET /api/native-features?year=&level=&province=&featureId=（可选）
 * 返回原始精度 FeatureCollection；返回结构与 fetchFeatures 一致并保留顶层 precision。

 * precision 必须是明确的 'native'；否则不冒充原图（保留服务端原值/空串）。
 *
 * 版本锁：第一个参数对象可传明确 rootVersion（Atlas/Compare 应传 prepareNativeFeatures()
 * 返回的 meta.rootVersion）；未传时在请求开始时同步快照 setNativeRootVersion 绑定值，
 * 兼容 Editor 等旧调用方。版本在请求开始时固定，整个缓存/共享任务/校验过程只用局部固定值，
 * 不回读可变的模块全局。需要版本时（显式或已绑定），响应缺 rootVersion 或版本漂移均抛
 * ApiError 拒绝；无绑定（旧 GeoJSON 导出等单调用兼容路径）保留原有宽容行为。
 */
export async function fetchNativeFeatures({ year, level, province, featureId, rootVersion, onProgress } = {}, signal) {
  const progress = typeof onProgress === 'function' ? onProgress : null
  const requestedYear = Number(year)
  const rawLevel = level == null ? '' : String(level).trim()
  const rawProvince = province == null ? '' : String(province).trim()
  const safeFeatureId = featureId == null ? '' : String(featureId).trim()
  const explicitRootVersion = typeof rootVersion === 'string' ? rootVersion.trim() : ''
  const invalidRootVersion = rootVersion != null && (typeof rootVersion !== 'string' || explicitRootVersion === '')
  const invalidYear = !Number.isInteger(requestedYear) || requestedYear < YEAR_MIN || requestedYear > YEAR_MAX
  const invalidLevel = !LEVELS.includes(rawLevel)
  // 服务端规则：省级允许 province=all 或六位省码；地级/县级只允许具体六位省码（all 拒绝）
  const invalidProvince = invalidLevel
    ? true
    : rawLevel === 'province'
      ? !(rawProvince === 'all' || /^\d{6}$/.test(rawProvince))
      : !/^\d{6}$/.test(rawProvince)
  const invalidFeatureId = safeFeatureId !== '' && !FEATURE_ID_RE.test(safeFeatureId)
  const rejection = (message) => ({
    year: Number.isFinite(requestedYear) ? requestedYear : year,
    level: rawLevel,
    province: rawProvince,
    features: [],
    precision: '',
    reviewedOverlay: normalizeReviewedOverlay(null),
    catalogueOnlyIds: [],
    warnings: [message],
    historicalReference: false,
    precisionNote: '',
    rejected: true
  })
  // 非法取值拒绝请求，绝不把无效层级默认成 province 或把有效单省/省码静默改成 all
  if (invalidYear) return rejection('请求参数无效，已拒绝：年份必须是 1949–2026 的四位年份')
  if (invalidLevel) return rejection('请求参数无效，已拒绝：level 必须是 province、prefecture 或 county')
  if (invalidProvince) return rejection('请求参数无效，已拒绝：province 必须是六位省级代码（省级可用 all）')
  if (invalidFeatureId) return rejection('请求参数无效，已拒绝：featureId 格式无效')
  if (invalidRootVersion) return rejection('请求参数无效，已拒绝：rootVersion 必须是非空字符串')
  const safeLevel = rawLevel
  const safeProvince = rawProvince
  const safeYear = String(requestedYear)
  // Pin the version at request start: explicit wins over the current binding.
  // Never consult the mutable global after this point for this request.
  const boundRootVersion = nativeRootVersion ? String(nativeRootVersion).trim() : ''
  const pinnedRootVersion = explicitRootVersion || boundRootVersion
  const rootKey = pinnedRootVersion || 'unset-root-version'
  const key = `${rootKey}|${safeYear}|${safeLevel}|${safeProvince}|${safeFeatureId}`
  if (signal && signal.aborted) throw abortError()
  // Validate the pinned root against the root meta snapshot before trusting
  // either cache layer or network:
  // - matching cached meta within TTL keeps the normal no-extra-meta path;
  // - a cached-meta mismatch (e.g. meta B cached while old root A is requested)
  //   is revalidated against the server and a still-mismatching root is rejected
  //   here, so stale old-root data can never be accepted or backfilled;
  // - after TTL expiry, refresh/validate meta the same fail-closed way.
  if (pinnedRootVersion && nativeMetaEverPrepared) {
    const cachedMeta = nativeMetaCacheGet()
    let metaForCheck = cachedMeta
    if (cachedMeta) {
      const cachedRoot = typeof cachedMeta.rootVersion === 'string' ? cachedMeta.rootVersion.trim() : ''
      if (cachedRoot !== pinnedRootVersion) {
        metaForCheck = await refreshNativeMetaForExplicitRoot(signal)
      }
    } else if (nativeMetaExpired) {
      metaForCheck = await prepareNativeFeatures(signal)
    }
    if (metaForCheck) {
      const metaRoot = typeof metaForCheck?.rootVersion === 'string' ? metaForCheck.rootVersion.trim() : ''
      if (!metaRoot) throw new ApiError('原精度要素根元数据无效：缺少 rootVersion')
      if (metaRoot !== pinnedRootVersion) {
        throw apiErrorWithCode('原始精度要素数据版本与当前根不一致', 'stale_root_version')
      }
      if (signal && signal.aborted) throw abortError()
    }
  }
  const requestStartMetaEpoch = nativeMetaEpoch
  const cached = cacheGet(nativeFeatureCache, key)
  if (cached) return cached

  return sharedRequest(`native-features|${key}`, async (sharedSignal, emitProgress) => {
    const again = cacheGet(nativeFeatureCache, key)
    if (again) return again
    const query = new URLSearchParams({
      year: safeYear,
      level: safeLevel,
      province: safeProvince
    })
    if (safeFeatureId) query.set('featureId', safeFeatureId)
    const nativeUrl = `${API_BASE}/native-features?${query}`
    let data
    if (safeFeatureId === '' && safeLevel === 'province'
      && safeProvince === 'all' && pinnedRootVersion) {
      const { requestNativeImmutable } = await import('./immutable-fullscope-cache.js')
      const onPartial = typeof emitProgress === 'function' ? (partialData) => {
        if (sharedSignal.aborted || !partialData || partialData.type !== 'FeatureCollection'
          || !Array.isArray(partialData.features) || !partialData.features.length
          || !Array.isArray(partialData.catalogueOnlyIds)) return
        const rawPartialPrecision = typeof partialData.precision === 'string'
          ? partialData.precision.trim().toLowerCase() : ''
        if (rawPartialPrecision !== 'native') return
        const partialRootVersion = typeof partialData.rootVersion === 'string'
          ? partialData.rootVersion.trim() : ''
        if (pinnedRootVersion && partialRootVersion !== pinnedRootVersion) return
        const partialParams = {
          year: requestedYear,
          level: safeLevel,
          province: safeProvince,
          featureId: safeFeatureId
        }
        const validation = validateNativeCollection(
          { ...partialData, features: partialData.features.slice() },
          partialParams
        )
        if (validation.issues.length || !validation.features.length) return
        emitProgress({
          year: requestedYear,
          level: safeLevel,
          province: safeProvince,
          features: validation.features,
          precision: rawPartialPrecision,
          reviewedOverlay: normalizeReviewedOverlay(partialData.reviewedOverlay),
          catalogueOnlyIds: normalizeCatalogueOnlyIds(partialData.catalogueOnlyIds),
          warnings: [...validation.notices],
          historicalReference: Boolean(partialData.historicalReference),
          precisionNote: partialData.precisionNote == null ? '' : String(partialData.precisionNote),
          rejected: false,
          rootVersion: partialRootVersion,
          scope: partialData.scope == null ? '' : String(partialData.scope),
          fullCoverage: typeof partialData.fullCoverage === 'boolean' ? partialData.fullCoverage : null,
          partial: Boolean(partialData.partial),
          previewOnly: Boolean(partialData.previewOnly),
          coverage: partialData.coverage && typeof partialData.coverage === 'object' && !Array.isArray(partialData.coverage) ? partialData.coverage : null,
          overlay: partialData.overlay && typeof partialData.overlay === 'object' && !Array.isArray(partialData.overlay) ? partialData.overlay : null
        })
      } : null
      const immutableOpts = {
        url: nativeUrl,
        timeout: 60000,
        params: {
          year: safeYear,
          level: safeLevel,
          province: safeProvince,
          rootVersion: pinnedRootVersion,
          anonymous: true
        }
      }
      if (onPartial) immutableOpts.onPartial = onPartial
      data = await requestNativeImmutable(immutableOpts, sharedSignal)
    } else {
      data = await requestJson(nativeUrl, { signal: sharedSignal, timeout: 60000 })
    }
    if (sharedSignal && sharedSignal.aborted) throw abortError()
    if (!data || data.type !== 'FeatureCollection' || !Array.isArray(data.features)) {
      throw new ApiError('原始精度要素数据格式不正确')
    }
    const responseRootVersion = typeof data.rootVersion === 'string' ? data.rootVersion.trim() : ''
    if (pinnedRootVersion) {
      if (!responseRootVersion) {
        invalidateStaleNativeMeta()
        throw apiErrorWithCode('原始精度数据缺少必需版本 rootVersion', 'missing_root_version')
      }
      if (responseRootVersion !== pinnedRootVersion) {
        invalidateStaleNativeMeta(responseRootVersion)
        throw apiErrorWithCode('原始精度数据版本与当前根不一致', 'stale_root_version')
      }
      if (nativeMetaEverPrepared && nativeMetaEpoch !== requestStartMetaEpoch) {
        const currentMeta = nativeMetaCacheGet()
        const currentRoot = currentMeta && typeof currentMeta.rootVersion === 'string'
          ? currentMeta.rootVersion.trim() : ''
        if (currentRoot !== pinnedRootVersion) {
          // A concurrent meta/root change happened while this old-root response
          // was in flight: never backfill the old-root second-level cache.
          throw apiErrorWithCode('原始精度数据版本与当前根不一致', 'stale_root_version')
        }
      }
    }
    const rawPrecision = typeof data.precision === 'string' ? data.precision.trim().toLowerCase() : ''
    const params = {
      year: requestedYear,
      level: safeLevel,
      province: safeProvince,
      featureId: safeFeatureId
    }
    const serverWarnings = Array.isArray(data.warnings)
      ? data.warnings.map((item) => String(item))
      : []
    let features = []
    let warnings = [...serverWarnings]
    if (rawPrecision === 'native') {
      // 只有明确声明 native 才做严格原图校验；有问题整体拒绝，不冒充原图
      const validation = validateNativeCollection(data, params)
      if (validation.issues.length) {
        throw new ApiError(`原始精度数据校验未通过：${validation.issues[0]}`)
      }
      features = validation.features
      warnings = [...validation.notices, ...serverWarnings]
    } else {
      // 非 native 结果保留服务端精度，不重写为 native；按概览数据规范化
      const fallback = { level: safeLevel, year: requestedYear }
      for (const raw of data.features) {
        const feature = normalizeFeature(raw, fallback)
        if (feature) features.push(feature)
      }
      warnings = [
        rawPrecision
          ? `接口返回 precision=${rawPrecision}，未认定为原始精度`
          : '接口未返回 precision 标记，未认定为原始精度',
        ...serverWarnings
      ]
    }
    const rawOverlay = data.reviewedOverlay
    const reviewedOverlay = normalizeReviewedOverlay(rawOverlay)
    if (rawOverlay != null && (typeof rawOverlay !== 'object' || Array.isArray(rawOverlay))) {
      warnings = [...warnings, '接口返回的 reviewedOverlay 格式无效，已忽略']
    }
    const rawCatalogueOnly = data.catalogueOnlyIds
    const catalogueOnlyIds = normalizeCatalogueOnlyIds(rawCatalogueOnly)
    if (rawCatalogueOnly != null && !Array.isArray(rawCatalogueOnly)) {
      warnings = [...warnings, '接口返回的 catalogueOnlyIds 格式无效，已忽略']
    }
    const result = {
      year: requestedYear,
      level: safeLevel,
      province: safeProvince,
      features,
      precision: rawPrecision,
      empty: rawPrecision === 'native' && features.length === 0 && !safeFeatureId,
      reviewedOverlay,
      catalogueOnlyIds,
      warnings,
      historicalReference: Boolean(data.historicalReference),
      precisionNote: data.precisionNote == null ? '' : String(data.precisionNote),
      rejected: false,
      rootVersion: responseRootVersion,
      scope: data.scope == null ? '' : String(data.scope),
      fullCoverage: typeof data.fullCoverage === 'boolean' ? data.fullCoverage : null,
      partial: Boolean(data.partial),
      previewOnly: Boolean(data.previewOnly),
      coverage: data.coverage && typeof data.coverage === 'object' && !Array.isArray(data.coverage) ? data.coverage : null,
      overlay: data.overlay && typeof data.overlay === 'object' && !Array.isArray(data.overlay) ? data.overlay : null
    }
    // 原始数据可能数十 MB：按字节与 TTL 限制缓存，绝不按条数随便缓存
    // 仅缓存明确 native 且通过校验的结果，避免未确认精度的响应被再次当作有效结果返回
    if (rawPrecision === 'native') {
      cacheSet(nativeFeatureCache, key, result, {
        max: NATIVE_CACHE_MAX,
        maxBytes: NATIVE_CACHE_BYTES,
        ttl: NATIVE_CACHE_TTL
      })
    }
    return result
  }, signal, progress)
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

/* ---------- 数据质量提示（Atlas / Compare / RegionExport 可共用的单一来源） ---------- */

export const HISTORICAL_REFERENCE_YEARS = Object.freeze({ from: 1949, to: 1979 })

export const BEIJING_1958_BOUNDARY_REVIEW = Object.freeze({
  key: 'bj1958-boundary-review',
  year: 1958,
  level: 'county',
  provinceCode: '110000'
})

function featureProvinceCode(feature) {
  if (!feature || typeof feature !== 'object') return ''
  const props = feature.properties && typeof feature.properties === 'object' ? feature.properties : feature
  const direct = trimmedText(props.provinceCode ?? feature.provinceCode)
  if (/^\d{6}$/.test(direct)) return direct
  const code = trimmedText(props.code ?? feature.code)
  if (!/^\d{6}$/.test(code)) return ''
  const lv = String(props.level ?? feature.level ?? '')
  return lv === 'province' ? code : `${code.slice(0, 2)}0000`
}

export function isBeijing1958BoundaryScope({ year, level, province, feature } = {}) {
  if (Number(year) !== BEIJING_1958_BOUNDARY_REVIEW.year) return false
  const lv = String(level || feature?.level || feature?.properties?.level || '')
  const prov = trimmedText(province)
  const featureProv = featureProvinceCode(feature)
  const featureCode = trimmedText(feature?.properties?.code ?? feature?.code)
  const isBeijing = prov === '110000' || featureProv === '110000' || featureCode === '110000' || /^1100\d{2}$/.test(featureCode)
  if (!isBeijing) return false
  if (lv === 'county' || String(feature?.level ?? feature?.properties?.level ?? '') === 'county') return true
  if (lv === 'province') return prov === '110000' || featureProv === '110000' || featureCode === '110000'
  return false
}

/**
 * 数据质量提示契约（纯数据、无副作用；不改几何，也不表示疑点已修复）：
 * qualityNotices({ year, level, province, feature }) -> Array<{
 *   key: string,
 *   tone: 'info' | 'warn',
 *   title: string,
 *   text: string,
 *   mutable: false,
 *   clue?: { year, level, province, featureId }
 * }>
 * - 1949–1979：历史参考重建；摄取原坐标不等于历史可靠（所有区域，info）。
 * - 1958 北京县级及北京市相关区：多区边界错挂与直线切分，待同年资料核对（warn，附线索范围）。
 * - 无关时间/地点返回空数组，调用方不渲染显眼警告。
 */
export function qualityNotices({ year, level, province, feature } = {}) {
  const notices = []
  const y = Number(year)
  if (Number.isInteger(y) && y >= HISTORICAL_REFERENCE_YEARS.from && y <= HISTORICAL_REFERENCE_YEARS.to) {
    notices.push({
      key: 'historical-reference',
      tone: 'info',
      title: '历史参考重建',
      text: '1949—1979 年为历史参考重建；摄取原始坐标不等同于该年份的历史可靠性，请结合同年资料核对。',
      mutable: false
    })
  }
  if (isBeijing1958BoundaryScope({ year, level, province, feature })) {
    const featureId = feature?.featureId == null ? '' : String(feature.featureId)
    notices.push({
      key: BEIJING_1958_BOUNDARY_REVIEW.key,
      tone: 'warn',
      title: '1958 北京县级边界待核对',
      text: '已发现多区边界错挂与直线切分痕迹，仍待 1958 年同年资料核对；当前仅原样展示，未作几何修正。',
      mutable: false,
      clue: {
        year: 1958,
        level: 'county',
        province: BEIJING_1958_BOUNDARY_REVIEW.provinceCode,
        featureId
      }
    })
  }
  return notices
}
