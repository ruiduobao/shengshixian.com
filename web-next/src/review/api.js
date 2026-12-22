/*
 * 本机审阅后端 API 客户端。
 *
 * 契约（与审阅后端代理确认）：
 *   GET  /api/session -> { authenticated: boolean, role: 'reviewer'|'admin'|'user'|null }
 *        云端部署由 Access 会话鉴权（同源 cookie）；本机服务无此接口，返回 404。
 *   GET  /api/reviews?status=pending|accepted|rejected|all  -> { proposals: [...] }
 *        GET 除 status=accepted 外需要 X-Review-Token 请求头（有口令时统一携带）；
 *        云端模式（mode='cloud'）不使用本机口令，只依赖同源会话。
 *   POST /api/reviews  { id, decision: 'accept'|'reject'|'revert', reason }
 *        必须携带 X-Review-Token（本机模式），返回 { proposal }。
 *   错误统一为 { error: '中文' }；冲突返回 HTTP 409。
 *   proposal.status 或 proposal.reviewStatus 均可能出现；
 *   几何建议的 oldValue/newValue 为 GeoJSON 纯 geometry 对象 JSON.stringify 后的字符串，
 *   可能附带 geometryVerified:false 与 geometryWarning。
 *
 * 口令只保存在调用方的内存变量里，本模块不写入任何持久化存储，也不打印口令。
 */

import { fetchSessionText } from '../shared/sessionFetch.js'

const STATUS_KEYS = new Set(['pending', 'accepted', 'rejected'])
const ALL_STATUSES = new Set(['pending', 'accepted', 'rejected', 'all'])
const DECISIONS = new Set(['accept', 'reject', 'revert'])
const REVIEW_ROLES = new Set(['reviewer', 'admin'])
const SESSION_ROLES = new Set(['reviewer', 'admin', 'user'])

export class ReviewApiError extends Error {
  constructor(message, options = {}) {
    super(message)
    this.name = 'ReviewApiError'
    this.status = Number(options.status || 0)
    this.kind = options.kind || 'api'
  }
}

export function isReviewRole(role) {
  return REVIEW_ROLES.has(role)
}

/** 仅本机回环主机直接进入本机口令模式（跳过 /api/session 探测）。 */
export function isLocalHost(hostname) {
  const raw = typeof hostname === 'string' ? hostname.trim().toLowerCase() : ''
  const host = raw.replace(/^\[/, '').replace(/\]$/, '')
  if (host === 'localhost' || host === '::1' || host === '::ffff:127.0.0.1') return true
  return /^127(?:\.\d{1,3}){3}$/.test(host)
}

function asText(value, max = 20_000) {
  if (value === null || value === undefined) return ''
  if (typeof value === 'string') {
    return value.length > max ? `${value.slice(0, max)}…` : value
  }
  if (typeof value === 'number' || typeof value === 'boolean' || typeof value === 'bigint') {
    return String(value)
  }
  try {
    const text = JSON.stringify(value)
    if (typeof text === 'string') return text.length > max ? `${text.slice(0, max)}…` : text
  } catch {
    /* ignore */
  }
  return ''
}

function pickStatus(raw) {
  for (const candidate of [raw.status, raw.reviewStatus, raw.review_status]) {
    if (typeof candidate === 'string' && candidate.trim()) return candidate.trim()
  }
  return ''
}

export function normalizeProposal(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null

  const id = raw.id
  if (id === null || id === undefined || id === '') return null
  if (typeof id !== 'string' && typeof id !== 'number') return null
  const idText = String(id)
  if (!idText.trim()) return null

  const statusRaw = pickStatus(raw)
  const key = statusRaw.toLowerCase()
  const status = STATUS_KEYS.has(key) ? key : 'unknown'

  const year = typeof raw.year === 'number' ? raw.year : asText(raw.year, 24)

  return {
    id,
    idText,
    year,
    level: asText(raw.level, 120),
    province: asText(raw.province, 300),
    featureId: asText(raw.featureId, 300),
    name: asText(raw.name, 600),
    field: asText(raw.field, 160),
    oldValue: raw.oldValue,
    newValue: raw.newValue,
    reason: asText(raw.reason, 20_000),
    source: asText(raw.source, 4000),
    status,
    statusRaw,
    createdAt: asText(raw.createdAt, 120),
    reviewReason: asText(raw.reviewReason, 20_000),
    reviewedAt: asText(raw.reviewedAt, 120),
    geometryVerified: raw.geometryVerified === false ? false : raw.geometryVerified === true ? true : null,
    geometryWarning: asText(raw.geometryWarning, 4000)
  }
}

function sanitizeServerMessage(text) {
  if (typeof text !== 'string') return ''
  return text
    .replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F]/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
    .slice(0, 300)
}

function fallbackForStatus(status) {
  if (status === 400 || status === 422) return '请求内容有误，请检查输入后重试。'
  if (status === 401 || status === 403) return '会话未授权或已过期，请重新登录后重试。'
  if (status === 404) return '未找到审阅接口（/api/reviews），请确认审阅后端已启动或部署配置正确。'
  if (status === 405) return '审阅接口不支持当前请求方式。'
  if (status === 409) return '该建议已被其他审阅操作处理，请刷新最新状态后再试。'
  if (status === 429) return '操作过于频繁，请稍候再试。'
  if (status >= 500) return '审阅服务暂时不可用，请稍后重试。'
  return `审阅服务返回错误（HTTP ${status}）。`
}

function kindForStatus(status) {
  if (status === 401 || status === 403) return 'auth'
  if (status === 409) return 'conflict'
  if (status === 400 || status === 422) return 'validation'
  return 'http'
}

async function errorFromResponse(response) {
  let raw = ''
  try {
    raw = await response.text()
  } catch {
    raw = ''
  }

  let message = ''
  if (raw && raw.length <= 100_000) {
    try {
      const data = JSON.parse(raw)
      if (data && typeof data === 'object' && typeof data.error === 'string') {
        message = sanitizeServerMessage(data.error)
      }
    } catch {
      /* 非 JSON 错误体，不直接展示 */
    }
  }
  const status = Number(response.status) || 0
  if (!message) message = fallbackForStatus(status)
  return new ReviewApiError(message, {
    status,
    kind: kindForStatus(status)
  })
}

function tokenHeaders(token) {
  const clean = typeof token === 'string' ? token.trim() : ''
  if (!clean) return {}
  // HTTP 头只能安全携带可打印 ASCII/ISO-8859-1 字符，避免 fetch 抛底层 TypeError
  if (/[^\x20-\x7E]/.test(clean)) {
    throw new ReviewApiError('审阅口令包含无法发送的字符，请检查后重试。', { kind: 'validation' })
  }
  return { 'X-Review-Token': clean }
}

async function requestJson(url, options = {}) {
  let response
  try {
    response = await fetch(url, options)
  } catch (error) {
    if (error && error.name === 'AbortError') throw error
    throw new ReviewApiError('无法连接审阅服务，请确认后端已启动后重试。', { kind: 'network' })
  }

  if (!response.ok) throw await errorFromResponse(response)

  let text = ''
  try {
    text = await response.text()
  } catch {
    throw new ReviewApiError('读取审阅服务响应失败，请稍后重试。', {
      status: response.status,
      kind: 'invalid'
    })
  }
  if (!text) {
    throw new ReviewApiError('审阅服务返回了空响应。', { status: response.status, kind: 'invalid' })
  }

  let data
  try {
    data = JSON.parse(text)
  } catch {
    throw new ReviewApiError('审阅服务返回了无法解析的内容。', {
      status: response.status,
      kind: 'invalid'
    })
  }
  if (data && typeof data === 'object' && !Array.isArray(data) && typeof data.error === 'string' && data.error.trim()) {
    throw new ReviewApiError(sanitizeServerMessage(data.error), { status: response.status, kind: 'api' })
  }
  return data
}

function extractProposals(data) {
  if (Array.isArray(data)) return data
  if (data && typeof data === 'object' && Array.isArray(data.proposals)) return data.proposals
  throw new ReviewApiError('审阅服务返回的数据格式不正确（缺少 proposals 列表）。', { kind: 'invalid' })
}

/**
 * 检测云端 Access 会话。
 *
 * - 127.0.0.1 / localhost / ::1：本机部署，直接返回 mode:'local'，不发 /api/session 请求，
 *   保持原口令流程。
 * - 其他主机：一律按云端处理，必须拿到合法的 /api/session 响应；
 *   404 / 503 等异常只提示服务不可用，绝不降级为本机口令模式（不会发送 X-Review-Token）。
 *
 * 返回：
 *   { mode: 'local', ... }                 本机回环地址，跳过探测
 *   { mode: 'cloud', authenticated, role } 云端会话有效，按角色决定是否可审阅
 *   { mode: 'error', message }             云端会话服务不可用/格式异常，需要给出说明并重试
 */
export async function fetchSession({ signal, hostname, force = false } = {}) {
  let host =
    typeof hostname === 'string'
      ? hostname
      : typeof window !== 'undefined' && window.location
        ? window.location.hostname
        : ''
  host = String(host || '').trim().toLowerCase().replace(/^\[/, '').replace(/\]$/, '')

  if (isLocalHost(host)) {
    return { mode: 'local', authenticated: false, role: null, forbidden: false, message: '' }
  }

  let response
  try {
    const raw = await fetchSessionText('/api/session', { signal, force })
    response = {
      status: raw.status,
      ok: raw.ok,
      async text() { return raw.text },
      async json() { return JSON.parse(raw.text) }
    }
  } catch (error) {
    if (error && (error.name === 'AbortError' || error.aborted)) throw error
    return {
      mode: 'error',
      authenticated: false,
      role: null,
      forbidden: false,
      message: '云端会话服务不可用：无法连接 /api/session，请检查网络或服务状态后重试。'
    }
  }

  if (response.status === 404) {
    return {
      mode: 'error',
      authenticated: false,
      role: null,
      forbidden: false,
      message: '云端会话服务不可用（/api/session 返回 404）：未找到会话接口，无法确认登录状态。本机口令已禁用，请检查云端部署后重试。'
    }
  }
  if (response.status === 503) {
    let detail = ''
    try {
      const text = await response.text()
      if (text && text.length <= 100_000) {
        try {
          const data = JSON.parse(text)
          if (data && typeof data === 'object' && typeof data.error === 'string') {
            detail = sanitizeServerMessage(data.error)
          }
        } catch {
          /* ignore */
        }
      }
    } catch {
      detail = ''
    }
    return {
      mode: 'error',
      authenticated: false,
      role: null,
      forbidden: false,
      message: `云端会话服务不可用（HTTP 503）${detail ? `：${detail}` : ''}。本机口令已禁用，请稍后重试。`
    }
  }
  if (response.status === 401) {
    return {
      mode: 'cloud',
      authenticated: false,
      role: null,
      forbidden: false,
      message: '云端会话未登录或已过期，请通过 Access 登录 /review/ 后重试。'
    }
  }
  if (response.status === 403) {
    return {
      mode: 'cloud',
      authenticated: false,
      role: null,
      forbidden: true,
      message: '当前云端会话没有访问审阅接口的权限（HTTP 403）。'
    }
  }
  if (!response.ok) {
    let message = ''
    try {
      const text = await response.text()
      if (text && text.length <= 100_000) {
        try {
          const data = JSON.parse(text)
          if (data && typeof data === 'object' && typeof data.error === 'string') {
            message = sanitizeServerMessage(data.error)
          }
        } catch {
          /* ignore */
        }
      }
    } catch {
      message = ''
    }
    return {
      mode: 'error',
      authenticated: false,
      role: null,
      forbidden: false,
      message: `云端会话服务异常（HTTP ${response.status}）${message ? `：${message}` : ''}，请稍后重试。本机口令已禁用。`
    }
  }

  let data
  try {
    data = await response.json()
  } catch {
    return {
      mode: 'error',
      authenticated: false,
      role: null,
      forbidden: false,
      message: '云端会话接口返回了无法解析的内容，可能是 Access 登录页；请通过 Access 重新访问 /review/。本机口令已禁用。'
    }
  }
  if (!data || typeof data !== 'object' || Array.isArray(data) || typeof data.authenticated !== 'boolean') {
    return {
      mode: 'error',
      authenticated: false,
      role: null,
      forbidden: false,
      message: '云端会话接口返回的数据格式不符合预期（缺少 authenticated 布尔值）。本机口令已禁用。'
    }
  }
  const rawRole = typeof data.role === 'string' ? data.role.trim().toLowerCase() : ''
  const role = SESSION_ROLES.has(rawRole) ? rawRole : null
  return {
    mode: 'cloud',
    authenticated: data.authenticated,
    role,
    forbidden: false,
    message: ''
  }
}

export async function listReviews({ status = 'pending', token = '', mode = 'local', signal } = {}) {
  const normalized = ALL_STATUSES.has(status) ? status : 'pending'
  const cloud = mode === 'cloud'
  const url = `/api/reviews?status=${encodeURIComponent(normalized)}`
  const baseHeaders = { Accept: 'application/json' }
  let headers = baseHeaders
  if (!cloud) {
    try {
      headers = { ...baseHeaders, ...tokenHeaders(token) }
    } catch (error) {
      // 口令含无法发送的字符时：accepted 是公开列表，仍可无口令读取
      if (normalized !== 'accepted') throw error
      headers = baseHeaders
    }
  }

  const options = {
    method: 'GET',
    headers,
    credentials: 'same-origin',
    cache: 'no-store',
    signal
  }

  let data
  try {
    data = await requestJson(url, options)
  } catch (error) {
    // 仅本机模式：accepted 列表在无口令时公开；携带的口令无效时降级为公开读取
    if (
      !cloud &&
      normalized === 'accepted' &&
      headers['X-Review-Token'] &&
      error instanceof ReviewApiError &&
      error.kind === 'auth'
    ) {
      data = await requestJson(url, { ...options, headers: baseHeaders })
    } else {
      throw error
    }
  }
  const rawList = extractProposals(data)
  return rawList.map(normalizeProposal).filter(Boolean)
}

export async function submitDecision({ id, decision, reason = '', token = '', mode = 'local', signal } = {}) {
  if (id === null || id === undefined || id === '' || (typeof id !== 'string' && typeof id !== 'number')) {
    throw new ReviewApiError('该建议缺少有效 ID，无法提交审阅决定。', { kind: 'validation' })
  }
  if (!DECISIONS.has(decision)) {
    throw new ReviewApiError('不支持的审阅操作。', { kind: 'validation' })
  }
  const textReason = typeof reason === 'string' ? reason : ''
  if (textReason.length > 20_000) {
    throw new ReviewApiError('审阅理由过长，请精简后再提交。', { kind: 'validation' })
  }

  const headers = {
    Accept: 'application/json',
    'Content-Type': 'application/json'
  }
  if (mode !== 'cloud') {
    Object.assign(headers, tokenHeaders(token))
  }
  const data = await requestJson('/api/reviews', {
    method: 'POST',
    headers,
    credentials: 'same-origin',
    cache: 'no-store',
    body: JSON.stringify({ id, decision, reason: textReason }),
    signal
  })
  if (!data || typeof data !== 'object' || !data.proposal) {
    return null
  }
  return normalizeProposal(data.proposal)
}
