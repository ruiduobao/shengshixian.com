/*
 * 提交线索页的同源 API 客户端。
 *
 * 契约：
 *   GET  /api/auth/session -> { user: null | { id, name }, providers: { email, github } }
 *   GET  /api/clues        -> { items: [{ id, description, source, year, level, province,
 *                                         featureId, name, createdAt, status,
 *                                         file: null | { name, size }, reviewReason }] }
 *   POST /api/clues        multipart/form-data：description 必填，source/year/level/province/
 *                          featureId/name 可选，file 单个可选最大 16 MiB -> { id }
 *   GET  /api/clues/{id}/file -> 附件文件
 *   失败统一为 { error }。
 *
 * 响应经白名单归一化，不向页面透传未约定的内部字段。
 */

import {
  MAX_FILE_BYTES,
  buildFormData,
  cleanText,
  normalizeClueItems,
  sanitizeErrorText,
  validateAttachment,
  validateClueForm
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
export async function fetchAuthSession({ fetchImpl, signal } = {}) {
  const doFetch = resolveFetch(fetchImpl)
  let response
  try {
    response = await doFetch('/api/auth/session', {
      method: 'GET',
      headers: { Accept: 'application/json' },
      credentials: 'same-origin',
      cache: 'no-store',
      signal
    })
  } catch (error) {
    if (isAbortError(error)) throw error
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

/** 提交一条线索；成功仅返回 { id }。 */
export async function submitClue({ fields, file = null, fetchImpl, signal } = {}) {
  const check = validateClueForm(fields || {})
  if (!check.ok) {
    throw new ClueApiError(check.message || '请检查填写内容后重试。', { kind: 'validation' })
  }
  if (file) {
    const fileCheck = validateAttachment(file)
    if (!fileCheck.ok) throw new ClueApiError(fileCheck.message, { kind: 'validation' })
  }

  const body = buildFormData(check.data, file || null)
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

