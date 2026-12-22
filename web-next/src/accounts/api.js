/*
 * 全站账户 API 客户端。
 *
 * 契约：
 *   GET  /api/auth/session -> { user: null | { id, name }, providers: { email, github } }
 *   POST /api/auth/email/start  { email } -> { ok: true }
 *   POST /api/auth/email/verify { email, code } -> { user: { id, name } }
 *   POST /api/auth/logout -> { ok: true }
 *   GET  /api/auth/github?returnTo=/... -> 跳转 GitHub 授权
 *   未配置返回 HTTP 503；错误统一为 { error: '中文' }。
 *
 * 邮箱与验证码只保留在调用方内存中，不写入持久化存储，也不打印。
 */

import { fetchSessionText } from '../shared/sessionFetch.js'

const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]+$/
const MAX_EMAIL = 254
const MAX_CODE = 64
const MAX_RETURN_TO = 2048

export class AuthApiError extends Error {
  constructor(message, options = {}) {
    super(message)
    this.name = 'AuthApiError'
    this.status = Number(options.status || 0)
    this.kind = options.kind || 'api'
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
  if (status === 401 || status === 403) return '登录状态无效或已过期，请重新登录。'
  if (status === 404) return '未找到登录服务接口（/api/auth），请确认服务已部署并配置。'
  if (status === 429) return '操作过于频繁，请稍候再试。'
  if (status === 503) return '登录服务尚未配置或暂不可用。'
  if (status >= 500) return '登录服务暂时不可用，请稍后重试。'
  return `登录服务返回错误（HTTP ${status}）。`
}

function kindForStatus(status) {
  if (status === 503) return 'unconfigured'
  if (status === 401 || status === 403) return 'auth'
  if (status === 404) return 'missing'
  if (status === 429) return 'rate'
  if (status === 400 || status === 422) return 'validation'
  return 'http'
}

async function parseJsonResponse(response) {
  let text = ''
  try {
    text = await response.text()
  } catch {
    throw new AuthApiError('读取登录服务响应失败，请稍后重试。', {
      status: response.status,
      kind: 'invalid'
    })
  }

  let data = null
  if (text && text.length <= 100_000) {
    try {
      const parsed = JSON.parse(text)
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) data = parsed
    } catch {
      data = null
    }
  }

  if (!response.ok) {
    const message =
      data && typeof data.error === 'string' ? sanitizeServerMessage(data.error) : ''
    throw new AuthApiError(message || fallbackForStatus(Number(response.status) || 0), {
      status: response.status,
      kind: kindForStatus(Number(response.status) || 0)
    })
  }

  if (!data) {
    throw new AuthApiError('登录服务返回了无法解析的内容。', {
      status: response.status,
      kind: 'invalid'
    })
  }
  if (typeof data.error === 'string' && data.error.trim()) {
    throw new AuthApiError(sanitizeServerMessage(data.error), {
      status: response.status,
      kind: 'api'
    })
  }
  return data
}

async function requestJson(url, { method = 'GET', body, signal, fetchImpl } = {}) {
  const headers = { Accept: 'application/json' }
  const init = {
    method,
    headers,
    credentials: 'same-origin',
    cache: 'no-store',
    signal
  }
  if (body !== undefined) {
    headers['Content-Type'] = 'application/json'
    init.body = JSON.stringify(body)
  }
  const doFetch =
    typeof fetchImpl === 'function'
      ? fetchImpl
      : (input, init) => fetch(input, init)

  let response
  try {
    response = await doFetch(url, init)
  } catch (error) {
    if (error && error.name === 'AbortError') throw error
    throw new AuthApiError('无法连接登录服务，请检查网络或服务状态后重试。', {
      kind: 'network'
    })
  }
  return parseJsonResponse(response)
}

function normalizeUser(raw) {
  if (raw === null) return null
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return undefined
  const rawId = raw.id
  if (rawId === null || rawId === undefined) return undefined
  if (typeof rawId !== 'string' && typeof rawId !== 'number') return undefined
  const id = String(rawId).trim()
  if (!id || typeof raw.name !== 'string') return undefined
  return { id, name: raw.name.trim().slice(0, 120) }
}

export function normalizeEmail(value) {
  return typeof value === 'string' ? value.trim() : ''
}

export function isValidEmail(value) {
  const email = normalizeEmail(value)
  return email.length > 0 && email.length <= MAX_EMAIL && EMAIL_RE.test(email)
}

/**
 * 仅允许站内路径作为登录后的返回地址。
 * 拒绝外站、协议相对地址、反斜杠、控制字符与 /login 自身（避免循环）。
 */
export function sanitizeReturnTo(raw, { origin, fallback = '/' } = {}) {
  const baseOrigin =
    origin ||
    (typeof window !== 'undefined' && window.location ? window.location.origin : '')
  if (typeof raw !== 'string' || !baseOrigin) return fallback
  const value = raw.trim()
  if (!value || value.length > MAX_RETURN_TO) return fallback
  if (!value.startsWith('/') || value.startsWith('//')) return fallback
  if (value.includes('\\') || /[\u0000-\u001f\u007f]/.test(value)) return fallback

  let url
  try {
    url = new URL(value, baseOrigin)
  } catch {
    return fallback
  }
  if (url.origin !== baseOrigin || url.username || url.password) return fallback
  let decodedPath
  try {
    decodedPath = decodeURIComponent(url.pathname)
  } catch {
    return fallback
  }
  if (decodedPath.startsWith('//') || decodedPath.includes('\\')) return fallback
  const normalizedPath = (decodedPath.replace(/\/+$/, '') || '/').toLowerCase()
  if (normalizedPath === '/login') return fallback
  return `${url.pathname}${url.search}${url.hash}`
}

export function githubLoginUrl(returnTo, { origin } = {}) {
  const safe = sanitizeReturnTo(returnTo, { origin })
  return `/api/auth/github?returnTo=${encodeURIComponent(safe)}`
}

export async function fetchAuthSession({ signal, fetchImpl, force = false } = {}) {
  let data
  if (typeof fetchImpl === 'function') {
    data = await requestJson('/api/auth/session', { signal, fetchImpl })
  } else {
    let raw
    try {
      raw = await fetchSessionText('/api/auth/session', { signal, force })
    } catch (error) {
      if (error && (error.name === 'AbortError' || error.aborted)) throw error
      throw new AuthApiError('无法连接登录服务，请检查网络或服务状态后重试。', {
        kind: 'network'
      })
    }
    const response = {
      status: raw.status,
      ok: raw.ok,
      async text() { return raw.text }
    }
    data = await parseJsonResponse(response)
  }
  const user = normalizeUser(data.user)
  if (user === undefined) {
    throw new AuthApiError('登录服务返回的用户信息格式不正确。', { kind: 'invalid' })
  }
  const providers = data.providers
  if (
    !providers ||
    typeof providers !== 'object' ||
    Array.isArray(providers) ||
    typeof providers.email !== 'boolean' ||
    typeof providers.github !== 'boolean'
  ) {
    throw new AuthApiError('登录服务返回的登录方式配置格式不正确。', { kind: 'invalid' })
  }
  return {
    user,
    providers: { email: providers.email, github: providers.github }
  }
}

export async function startEmailVerification({ email, signal, fetchImpl } = {}) {
  const clean = normalizeEmail(email)
  if (!isValidEmail(clean)) {
    throw new AuthApiError('请输入有效的邮箱地址。', { kind: 'validation' })
  }
  const data = await requestJson('/api/auth/email/start', {
    method: 'POST',
    body: { email: clean },
    signal,
    fetchImpl
  })
  if (data.ok !== true) {
    throw new AuthApiError('邮件验证码请求未被服务端确认，请稍后重试。', {
      kind: 'invalid'
    })
  }
  return { ok: true }
}

export async function verifyEmailCode({ email, code, signal, fetchImpl } = {}) {
  const cleanEmail = normalizeEmail(email)
  const cleanCode = typeof code === 'string' ? code.trim() : ''
  if (!isValidEmail(cleanEmail)) {
    throw new AuthApiError('邮箱地址无效，请返回上一步重新填写。', { kind: 'validation' })
  }
  if (!cleanCode || cleanCode.length > MAX_CODE) {
    throw new AuthApiError('请输入有效的邮箱验证码。', { kind: 'validation' })
  }
  const data = await requestJson('/api/auth/email/verify', {
    method: 'POST',
    body: { email: cleanEmail, code: cleanCode },
    signal,
    fetchImpl
  })
  const user = normalizeUser(data.user)
  if (!user) {
    throw new AuthApiError('登录服务未返回有效的用户信息，请稍后重试。', {
      kind: 'invalid'
    })
  }
  return { user }
}

export async function logout({ signal, fetchImpl } = {}) {
  const data = await requestJson('/api/auth/logout', {
    method: 'POST',
    body: {},
    signal,
    fetchImpl
  })
  if (data.ok !== true) {
    throw new AuthApiError('退出登录未被服务端确认，请稍后重试。', { kind: 'invalid' })
  }
  return { ok: true }
}
