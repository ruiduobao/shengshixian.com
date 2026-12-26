/*
 * 轻量公开父属关系读取器（与 work/atlas-drill-20261220/relations/api-contract.json 兼容）。
 *
 * 合同：
 *   GET /relations/index.json
 *     index.years[String(year)][provinceCode] -> { key, bytes, sha256, ... }
 *   GET /relations/{entry.key}
 *     校验真实 bytes 与 sha256 后再解析；仅接受同 schema、同年、同省的公开关系文件。
 *
 * 边界：
 * - 只读取 /relations/ 静态轻索引与单个年份+省份文件；不请求 native geometry、不读全国包；
 * - 任何缺失/404/校验失败/格式异常均返回 null（fail closed），调用方保留既有安全回退；
 * - 支持 AbortSignal；旧请求由调用方序号/中止保护，避免弱网旧响应覆盖。
 */

const INDEX_SCHEMA = 'ctamap.public-parent-relation-index.v2'
const FILE_SCHEMA = 'ctamap.public-parent-relation.compact.v1'
const SHA256_RE = /^[0-9a-f]{64}$/i
const PROVINCE_RE = /^[0-9]{6}$/

function abortError() {
  const error = new Error('父属关系请求已取消')
  error.name = 'AbortError'
  error.aborted = true
  return error
}

function isAborted(signal) {
  return Boolean(signal && signal.aborted)
}

function throwIfAborted(signal) {
  if (isAborted(signal)) throw abortError()
}

function safeRelationKey(key) {
  if (typeof key !== 'string' || !key) return ''
  if (key.startsWith('/') || key.includes('\\') || key.includes('?')) return ''
  const parts = key.split('/')
  if (!parts.length || parts.some((part) => !part || part === '.' || part === '..')) return ''
  return parts.map((part) => encodeURIComponent(part)).join('/')
}

async function sha256Hex(bytes, subtleImpl) {
  if (!subtleImpl || typeof subtleImpl.digest !== 'function') return ''
  const digest = await subtleImpl.digest('SHA-256', bytes)
  return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, '0')).join('')
}

export function createParentRelationLoader({
  fetchImpl = null,
  basePath = '/relations',
  cacheSize = 12,
  subtleImpl = (typeof globalThis !== 'undefined' && globalThis.crypto && globalThis.crypto.subtle) || null
} = {}) {
  const base = String(basePath || '/relations').replace(/\/+$/, '') || '/relations'
  const maxEntries = Number.isInteger(cacheSize) && cacheSize > 0 ? cacheSize : 12
  const fetchFn = typeof fetchImpl === 'function'
    ? (url, init) => fetchImpl(url, init)
    : ((typeof globalThis !== 'undefined' && typeof globalThis.fetch === 'function')
      ? (url, init) => globalThis.fetch(url, init)
      : null)
  function normalizeRoot(rootVersion) {
    return rootVersion == null ? '' : String(rootVersion).trim()
  }

  function createRootState() {
    return {
      docCache: new Map(),
      indexPromise: null,
      indexValue: null
    }
  }

  // 每个 rootVersion 只绑一份 state（docCache/indexPromise/indexValue）。
  // 切换 rootVersion 或 clearCache 时直接替换 state 对象；旧请求闭包只持有旧 state，
  // 即使慢响应晚到也无法回写当前版本，也不会与当前根共用在途 index/doc 缓存。
  let activeRootKey = ''
  let activeState = createRootState()

  function stateFor(rootKey) {
    if (rootKey !== activeRootKey) {
      activeRootKey = rootKey
      activeState = createRootState()
    }
    return activeState
  }

  function isActiveState(state, rootKey) {
    return state === activeState && rootKey === activeRootKey
  }

  function cacheGet(state, key) {
    if (!state.docCache.has(key)) return undefined
    const value = state.docCache.get(key)
    state.docCache.delete(key)
    state.docCache.set(key, value)
    return value
  }

  function cacheSet(state, key, value) {
    if (!isActiveState(state, activeRootKey)) return
    if (state.docCache.has(key)) state.docCache.delete(key)
    state.docCache.set(key, value)
    while (state.docCache.size > maxEntries) state.docCache.delete(state.docCache.keys().next().value)
  }

  async function loadIndexForState(state, rootKey) {
    if (state.indexValue) return state.indexValue
    if (state.indexPromise) return state.indexPromise
    if (!fetchFn) return null
    let promise = null
    promise = (async () => {
      try {
        const response = await fetchFn(`${base}/index.json`, {
          method: 'GET',
          headers: { Accept: 'application/json' },
          credentials: 'same-origin',
          cache: 'no-store'
        })
        if (!response || !response.ok) return null
        const data = await response.json()
        if (!data || typeof data !== 'object' || data.schema !== INDEX_SCHEMA
          || !data.years || typeof data.years !== 'object' || Array.isArray(data.years)) {
          return null
        }
        // 旧 root 的慢 index 响应不得写回当前版本缓存的 indexValue。
        if (isActiveState(state, rootKey)) state.indexValue = data
        return data
      } catch {
        return null
      } finally {
        if (state.indexPromise === promise) state.indexPromise = null
      }
    })()
    state.indexPromise = promise
    return promise
  }

  async function loadIndex(rootVersion) {
    const key = arguments.length === 0 ? activeRootKey : normalizeRoot(rootVersion)
    const state = stateFor(key)
    return loadIndexForState(state, key)
  }

  async function load(year, provinceCode, { signal = null, rootVersion = '' } = {}) {
    const y = Number(year)
    const prov = String(provinceCode == null ? '' : provinceCode).trim()
    if (!Number.isInteger(y) || y < 1949 || y > 2026 || !PROVINCE_RE.test(prov)) return null
    throwIfAborted(signal)
    const rootKey = normalizeRoot(rootVersion)
    // rootVersion 隔离：切根后不得复用旧根 index/doc 缓存；旧请求结果只写旧 root 的 state。
    const state = stateFor(rootKey)
    const cacheKey = `${y}|${prov}`
    const cached = cacheGet(state, cacheKey)
    if (cached) return cached
    const index = await loadIndexForState(state, rootKey)
    throwIfAborted(signal)
    const entry = index && index.years && index.years[String(y)] && index.years[String(y)][prov]
    if (!entry || typeof entry !== 'object') return null
    const key = safeRelationKey(entry.key)
    if (!key) return null
    if (!Number.isSafeInteger(entry.bytes) || entry.bytes <= 0
      || typeof entry.sha256 !== 'string' || !SHA256_RE.test(entry.sha256)) return null
    if (!fetchFn) return null
    let response
    try {
      response = await fetchFn(`${base}/${key}`, {
        method: 'GET',
        headers: { Accept: 'application/json' },
        credentials: 'same-origin',
        cache: 'no-store',
        signal: signal || undefined
      })
    } catch (error) {
      if (isAborted(signal) || (error && error.name === 'AbortError')) throw abortError()
      return null
    }
    throwIfAborted(signal)
    if (!response || !response.ok) return null
    let buffer
    try {
      buffer = await response.arrayBuffer()
    } catch (error) {
      if (isAborted(signal) || (error && error.name === 'AbortError')) throw abortError()
      return null
    }
    throwIfAborted(signal)
    const bytes = new Uint8Array(buffer)
    if (bytes.byteLength !== entry.bytes) return null
    let actualSha = ''
    try {
      actualSha = await sha256Hex(bytes, subtleImpl)
    } catch {
      return null
    }
    if (!actualSha || actualSha.toLowerCase() !== entry.sha256.toLowerCase()) return null
    let doc
    try {
      doc = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes))
    } catch {
      return null
    }
    if (!doc || typeof doc !== 'object' || doc.schema !== FILE_SCHEMA
      || Number(doc.year) !== y
      || !doc.prefectures || typeof doc.prefectures !== 'object' || Array.isArray(doc.prefectures)
      || !doc.counties || typeof doc.counties !== 'object' || Array.isArray(doc.counties)) {
      return null
    }
    if (!doc.sourceVersionId || doc.sourceVersionId !== index.sourceVersionId) return null
    if (entry.provinceFeatureId && doc.provinceFeatureId !== entry.provinceFeatureId) return null
    // 慢响应回写保护：仅当请求仍属于当前 root 的 state 时才写入 docCache。
    if (isActiveState(state, rootKey)) cacheSet(state, cacheKey, doc)
    return doc
  }

  function clearCache() {
    activeRootKey = ''
    activeState = createRootState()
  }

  return { load, loadIndex, clearCache }
}
