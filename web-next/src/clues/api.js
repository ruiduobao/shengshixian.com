/*
 * 留言板与线索提交页的同源 API 客户端（免登录，无需账号或会话）。
 *
 * 契约：
 *   GET  /api/clues/public -> 匿名公开投影 { items: [{ sourceKey, body, author,
 *                          time, source, parentSourceKey }], nextOffset }
 *                          author 为公开用户名；接口永不返回邮箱。
 *                          threads=1 时 limit/offset 按顶层线程分页，
 *                          整条线程（含管理员回复）同页返回。
 *   POST /api/clues/public application/json：{ username, email, body, source?, sourceUrl? }
 *                          username/email 必填，body 1–5000；成功 201 { sourceKey }
 *   POST /api/clues        multipart/form-data：username/email/description 必填，
 *                          source/year/level/province/featureId/name/file 可选，
 *                          单个附件 ≤ 16 MiB；主动公开时附带 publicRelease/
 *                          publicBody/publicAuthor/publicTime/publicSource -> 201 { id }
 *   失败统一为 { error }，错误信息经清洗后返回。
 *
 * 响应经白名单归一化，不向页面透传未约定的内部字段；联系方式绝不写入 URL、
 * 草稿、日志或公开投影模型。
 */

import {
  MAX_FILE_BYTES,
  buildFormData,
  cleanText,
  normalizePublicClueList,
  sanitizeErrorText,
  validateAttachment,
  validateClueForm,
  validateGuestContact,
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
  if (typeof globalFetch === 'function') return (url, options) => globalFetch(url, options)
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
  if (status === 401 || status === 403) return '请求未被接受，请稍后重试。'
  if (status === 404) return '未找到留言或线索服务接口，请确认服务已就绪。'
  if (status === 405) return '接口不支持当前请求方式。'
  if (status === 413) return `附件过大，单个文件不能超过 ${Math.round(MAX_FILE_BYTES / 1024 / 1024)} MiB。`
  if (status === 415) return '附件格式不受支持，请上传 ZIP、7z、RAR、GeoJSON、GPKG、PDF、PNG 或 JPEG。'
  if (status === 429) return '操作过于频繁，请稍候再试。'
  if (status === 503) return '留言与线索服务尚未配置或暂不可用，请稍后重试。'
  if (status >= 500) return '服务暂时不可用，请稍后重试。'
  return `请求未完成（HTTP ${status || '未知'}），请稍后重试。`
}

function kindForStatus(status, fallback) {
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
    throw networkError('无法读取公开留言，请检查网络后重试。')
  }
  if (!response) throw new ClueApiError('公开留言服务未返回响应，请稍后重试。', { kind: 'invalid' })
  if (!response.ok) throw await errorFromResponse(response)
  const data = await parseSuccessJson(response)
  const list = normalizePublicClueList(data)
  if (!list) {
    throw new ClueApiError('公开留言返回的数据格式不正确，请稍后重试。', {
      status: response.status,
      kind: 'invalid'
    })
  }
  return list
}

/**
 * 匿名发表公开留言：JSON 顶层必须包含 username / email / body。
 * 成功仅返回 201 { sourceKey }；邮箱不会进入公开模型，也不承诺邮件已发送。
 */
export async function submitPublicMessage({ username, email, body, source = '', sourceUrl = '', fetchImpl, signal } = {}) {
  const check = validatePublicMessage({ username, email, body, source, sourceUrl })
  if (!check.ok) {
    throw new ClueApiError(check.message || '请检查留言内容后重试。', { kind: 'validation' })
  }
  const payload = {
    username: check.data.username,
    email: check.data.email,
    body: check.data.body
  }
  if (check.data.source) payload.source = check.data.source
  if (check.data.sourceUrl) payload.sourceUrl = check.data.sourceUrl
  const doFetch = resolveFetch(fetchImpl)
  let response
  try {
    response = await doFetch('/api/clues/public', {
      method: 'POST',
      headers: {
        Accept: 'application/json',
        'Content-Type': 'application/json'
      },
      credentials: 'omit',
      cache: 'no-store',
      body: JSON.stringify(payload),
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

/**
 * 提交线索（默认私有，不展示列表或附件链接）：multipart 顶层必填 username/email/description。
 * 成功仅返回 201 { id }；附件与联系方式不进入公开模型。
 */
export async function submitClue({
  fields,
  file = null,
  publicFields = null,
  contact = null,
  fetchImpl,
  signal
} = {}) {
  const check = validateClueForm(fields || {})
  if (!check.ok) {
    throw new ClueApiError(check.message || '请检查填写内容后重试。', { kind: 'validation' })
  }
  const contactCheck = validateGuestContact(contact || {})
  if (!contactCheck.ok) {
    throw new ClueApiError(contactCheck.message || '请填写用户名与邮箱。', { kind: 'validation' })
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

  const body = buildFormData(check.data, file || null, publicData, contactCheck.data)
  const doFetch = resolveFetch(fetchImpl)
  let response
  try {
    response = await doFetch('/api/clues', {
      method: 'POST',
      headers: { Accept: 'application/json' },
      credentials: 'omit',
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
