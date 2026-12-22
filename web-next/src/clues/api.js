/*
 * 提交线索页的同源 API 客户端。
 *
 * 契约：
 *   GET  /api/auth/session -> { user: null | { id, name }, providers: { email, github } }
 *   GET  /api/clues        -> { items: [{ id, description, source, year, level, province,
 *                                         featureId, name, createdAt, status,
 *                                         file: null | { name, size }, reviewReason }] }
 *   GET  /api/clues/public -> 匿名公开投影 { items: [{ sourceKey, body, author,
 *                          time, source, parentSourceKey }], nextOffset }；
 *                          threads=1 时 limit/offset 按顶层线程分页，整条线程（含嵌套回复）同页返回
 *   POST /api/clues        multipart/form-data：description 必填，source/year/level/province/
 *                          featureId/name 可选，file 单个可选最大 16 MiB；
 *                          主动公开时附带 publicRelease/publicBody/publicAuthor/
 *                          publicTime/publicSource -> { id }
 *   GET  /api/clues/{id}/file -> 附件文件
 *   失败统一为 { error }。
 *
 * 响应经白名单归一化，不向页面透传未约定的内部字段。
 */

import { fetchSessionText } from '../shared/sessionFetch.js'
import {
  MAX_FILE_BYTES,
  buildFormData,
  cleanText,
  normalizeClueItems,
  normalizePublicClueList,
  sanitizeErrorText,
  validateAttachment,
  validateClueForm,
  validatePublicFields,
  validatePublicMessage
} from './contract.js'

export class ClueApiError extends Error {
  constructor(message, options = {}) {
    super(message)
    this.name = 'ClueApiError'
    this.status = Number(options.status) || 0
    this.kind = options.kind || 'api'
  }
}

function resolveFetch(fetchImpl) {
  if (typeof fetchImpl === 'function') return (url, options) => fetchImpl(url, options)
  const globalFetch = typeof globalThis !== 'undefined' ? globalThis.fetch : null
  if (typeof globalFetch === 'function') return (url, options) => globalThis.fetch(url, options)
  throw new ClueApiError('当前浏览器不支持网络请求，请升级浏览器后重试。', { kind: 'network' })
}

async function readBodyText(response) {
  if (response && typeof response.text === 'function') {
    try {
      return await response.text()
    } catch {
      return ''
    }
  }
  if (response && typeof response.json === 'function') {
    try {
      const data = await response.json()
      return data === undefined ? '' : JSON.stringify(data)
    } catch {
      return ''
    }
  }
  return ''
}

function fallbackForStatus(status) {
  if (status === 400 || status === 422) return '提交内容有误，请检查后重试。'
  if (status === 401 || status === 403) return '登录状态已失效，请重新登录后重试。'
  if (status === 404) return '未找到线索服务接口，请确认服务已就绪。'
  if (status === 405) return '接口不支持当前请求方式。'
  if (status === 413) return `附件过大，单个文件不能超过 ${Math.round(MAX_FILE_BYTES / 1024 / 1024)} MiB。`
  if (status === 415) return '附件格式不受支持，请上传 ZIP、7z、RAR、GeoJSON、GPKG、PDF、PNG 或 JPEG。'
  if (status === 429) return '操作过于频繁，请稍候再试。'
  if (status === 503) {
    return '登录与线索服务尚未配置或暂不可用，公开地图、数据查询与下载无需登录仍可使用。'
  }
  if (status >= 500) return '服务暂时不可用，请稍后重试。'
  return `请求未完成（HTTP ${status || '未知'}），请稍后重试。`
}

function kindForStatus(status, fallback) {
  if (status === 401 || status === 403) return 'auth'
  if (status === 503) return 'unconfigured'
  if (status === 400 || status === 413 || status === 415 || status === 422) return fallback || 'validation'
  return fallback || 'http'
}

async function errorFromResponse(response, options = {}) {
  const status = Number(response && response.status) || 0
  const text = await readBodyText(response)
  let message = ''
  if (text && text.length <= 100000) {
    try {
      const data = JSON.parse(text)
      if (data && typeof data === 'object' && !Array.isArray(data) && typeof data.error === 'string') {
        message = sanitizeErrorText(data.error, '')
      }
    } catch {
      /* 非 JSON 错误体不直接展示 */
    }
  }
  if (!message) message = fallbackForStatus(status)
  return new ClueApiError(message, {
    status,
    kind: kindForStatus(status, options.kind)
  })
}

async function parseSuccessJson(response) {
  const status = Number(response && response.status) || 0
  const text = await readBodyText(response)
  if (!text || !text.trim()) {
    throw new ClueApiError('服务返回了空响应，请稍后重试。', { status, kind: 'invalid' })
  }
  let data
  try {
    data = JSON.parse(text)
  } catch {
    throw new ClueApiError('服务返回了无法解析的内容，请稍后重试。', { status, kind: 'invalid' })
  }
  if (data && typeof data === 'object' && !Array.isArray(data) && typeof data.error === 'string' && data.error.trim()) {
    throw new ClueApiError(sanitizeErrorText(data.error, '操作未完成，请稍后重试。'), { status, kind: 'api' })
  }
  return data
}

function isAbortError(error) {
  return Boolean(error && error.name === 'AbortError')
}

function networkError(message) {
  return new ClueApiError(message, { kind: 'network' })
}

/** 读取登录会话；只映射 user.id / user.name 与 providers 布尔值。 */
export async function fetchAuthSession({ fetchImpl, signal, force = false } = {}) {
  let response
  try {
    if (typeof fetchImpl === 'function') {
      const doFetch = resolveFetch(fetchImpl)
      response = await doFetch('/api/auth/session', {
        method: 'GET',
        headers: { Accept: 'application/json' },
        credentials: 'same-origin',
        cache: 'no-store',
        signal
      })
    } else {
      const raw = await fetchSessionText('/api/auth/session', { signal, force })
      response = {
        status: raw.status,
        ok: raw.ok,
        async text() { return raw.text }
      }
    }
  } catch (error) {
    if (isAbortError(error) || error?.aborted) throw error
    throw networkError('无法连接登录服务，请检查网络后重试。')
  }
  if (!response) throw new ClueApiError('登录服务未返回响应，请稍后重试。', { kind: 'invalid' })
  if (response.status === 401 || response.status === 403) {
    return { user: null, providers: { email: false, github: false } }
  }
  if (!response.ok) throw await errorFromResponse(response)

  let data
  try {
    data = await parseSuccessJson(response)
  } catch (error) {
    if (error instanceof ClueApiError) throw error
    throw new ClueApiError('登录服务返回了无法解析的内容，请稍后重试。', {
      status: response.status,
      kind: 'invalid'
    })
  }
  if (!data || typeof data !== 'object' || Array.isArray(data)) {
    throw new ClueApiError('登录服务返回的数据格式不正确，请稍后重试。', {
      status: response.status,
      kind: 'invalid'
    })
  }

  let user = null
  if (data.user !== null && data.user !== undefined) {
    if (typeof data.user !== 'object' || Array.isArray(data.user)) {
      throw new ClueApiError('登录服务返回的用户信息格式不正确，请稍后重试。', {
        status: response.status,
        kind: 'invalid'
      })
    }
    const idRaw = data.user.id
    if (
      (typeof idRaw !== 'string' && typeof idRaw !== 'number') ||
      !cleanText(idRaw, 160) ||
      typeof data.user.name !== 'string'
    ) {
      throw new ClueApiError('登录服务返回的用户信息格式不正确，请稍后重试。', {
        status: response.status,
        kind: 'invalid'
      })
    }
    user = {
      id: cleanText(idRaw, 160),
      name: cleanText(data.user.name, 120) || '已登录用户'
    }
  }

  const rawProviders =
    data.providers && typeof data.providers === 'object' && !Array.isArray(data.providers)
      ? data.providers
      : {}
  const providers = {
    email: rawProviders.email === true,
    github: rawProviders.github === true
  }
  return { user, providers }
}

/** 读取本人提交记录；仅返回白名单字段。 */
export async function listClues({ fetchImpl, signal } = {}) {
  const doFetch = resolveFetch(fetchImpl)
  let response
  try {
    response = await doFetch('/api/clues', {
      method: 'GET',
      headers: { Accept: 'application/json' },
      credentials: 'same-origin',
      cache: 'no-store',
      signal
    })
  } catch (error) {
    if (isAbortError(error)) throw error
    throw networkError('无法读取提交记录，请检查网络后重试。')
  }
  if (!response) throw new ClueApiError('提交记录服务未返回响应，请稍后重试。', { kind: 'invalid' })
  if (!response.ok) throw await errorFromResponse(response)
  const data = await parseSuccessJson(response)
  const items = normalizeClueItems(data)
  if (!items) {
    throw new ClueApiError('提交记录返回的数据格式不正确，请稍后重试。', {
      status: response.status,
      kind: 'invalid'
    })
  }
  return items
}

/** 读取匿名公开线索投影；支持 limit/offset 分页，threads=true 时按顶层线程分页。 */
export async function listPublicClues({ limit, offset, threads = false, fetchImpl, signal } = {}) {
  const params = new URLSearchParams()
  if (limit !== undefined && limit !== null) {
    if (!Number.isSafeInteger(limit) || limit < 1 || limit > 100) {
      throw new ClueApiError('每页数量请控制在 1–100 条之间。', { kind: 'validation' })
    }
    params.set('limit', String(limit))
  }
  if (offset !== undefined && offset !== null) {
    if (!Number.isSafeInteger(offset) || offset < 0) {
      throw new ClueApiError('分页偏移量无效。', { kind: 'validation' })
    }
    params.set('offset', String(offset))
  }
  if (threads !== false && threads !== true) {
    throw new ClueApiError('公开线索分页参数无效。', { kind: 'validation' })
  }
  if (threads) params.set('threads', '1')
  const query = params.toString()
  const doFetch = resolveFetch(fetchImpl)
  let response
  try {
    response = await doFetch(`/api/clues/public${query ? `?${query}` : ''}`, {
      method: 'GET',
      headers: { Accept: 'application/json' },
      credentials: 'omit',
      cache: 'no-store',
      signal
    })
  } catch (error) {
    if (isAbortError(error)) throw error
    throw networkError('无法读取公开线索，请检查网络后重试。')
  }
  if (!response) throw new ClueApiError('公开线索服务未返回响应，请稍后重试。', { kind: 'invalid' })
  if (!response.ok) throw await errorFromResponse(response)
  const data = await parseSuccessJson(response)
  const list = normalizePublicClueList(data)
  if (!list) {
    throw new ClueApiError('公开线索返回的数据格式不正确，请稍后重试。', {
      status: response.status,
      kind: 'invalid'
    })
  }
  return list
}

/** 直接发表公开留言；成功仅返回 { sourceKey }，不进入私有审核队列。 */
export async function submitPublicMessage({ body, author = '', fetchImpl, signal } = {}) {
  const check = validatePublicMessage({ body, author })
  if (!check.ok) {
    throw new ClueApiError(check.message || '请检查留言内容后重试。', { kind: 'validation' })
  }
  const doFetch = resolveFetch(fetchImpl)
  let response
  try {
    response = await doFetch('/api/clues/public', {
      method: 'POST',
      headers: {
        Accept: 'application/json',
        'Content-Type': 'application/json'
      },
      credentials: 'same-origin',
      cache: 'no-store',
      body: JSON.stringify({ body: check.data.body, author: check.data.author }),
      signal
    })
  } catch (error) {
    if (isAbortError(error)) throw error
    throw networkError('无法连接留言服务，请检查网络后重试。')
  }
  if (!response) throw new ClueApiError('留言服务未返回响应，请稍后重试。', { kind: 'invalid' })
  if (!response.ok) throw await errorFromResponse(response, { kind: 'validation' })
  const data = await parseSuccessJson(response)
  if (!data || typeof data !== 'object' || Array.isArray(data)) {
    throw new ClueApiError('留言结果无法确认，请稍后重试。', { status: response.status, kind: 'invalid' })
  }
  const sourceKey = cleanText(data.sourceKey, 200)
  if (!sourceKey) {
    throw new ClueApiError('留言结果无法确认，请稍后重试。', { status: response.status, kind: 'invalid' })
  }
  return { sourceKey }
}

/** 提交一条线索；成功仅返回 { id }。 */
export async function submitClue({ fields, file = null, publicFields = null, fetchImpl, signal } = {}) {
  const check = validateClueForm(fields || {})
  if (!check.ok) {
    throw new ClueApiError(check.message || '请检查填写内容后重试。', { kind: 'validation' })
  }
  if (file) {
    const fileCheck = validateAttachment(file)
    if (!fileCheck.ok) throw new ClueApiError(fileCheck.message, { kind: 'validation' })
  }
  let publicData = null
  if (publicFields && typeof publicFields === 'object' && publicFields.release === true) {
    const publicCheck = validatePublicFields(publicFields, true)
    if (!publicCheck.ok) {
      throw new ClueApiError(publicCheck.message || '请检查公开内容后重试。', { kind: 'validation' })
    }
    publicData = { ...publicCheck.data, release: true }
  }

  const body = buildFormData(check.data, file || null, publicData)
  const doFetch = resolveFetch(fetchImpl)
  let response
  try {
    response = await doFetch('/api/clues', {
      method: 'POST',
      headers: { Accept: 'application/json' },
      credentials: 'same-origin',
      cache: 'no-store',
      body,
      signal
    })
  } catch (error) {
    if (isAbortError(error)) throw error
    throw networkError('无法连接线索服务，上传未完成，请检查网络后重试。')
  }
  if (!response) throw new ClueApiError('线索服务未返回响应，上传结果未知，请稍后重试。', { kind: 'invalid' })
  if (!response.ok) throw await errorFromResponse(response, { kind: 'validation' })

  const data = await parseSuccessJson(response)
  if (!data || typeof data !== 'object' || Array.isArray(data)) {
    throw new ClueApiError('提交结果无法确认，请稍后重试。', { status: response.status, kind: 'invalid' })
  }
  const rawId = data.id
  if ((typeof rawId !== 'string' && typeof rawId !== 'number') || !cleanText(rawId, 160)) {
    throw new ClueApiError('提交结果无法确认，请稍后重试。', { status: response.status, kind: 'invalid' })
  }
  return { id: cleanText(rawId, 160) }
}

/** 生成本人附件的同源下载地址。 */
export function clueFileUrl(id) {
  if (typeof id !== 'string' && typeof id !== 'number') return ''
  const text = cleanText(id, 160)
  if (!text) return ''
  return `/api/clues/${encodeURIComponent(text)}/file`
}
