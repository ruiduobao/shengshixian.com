/*
 * 审核台数据访问层（/review/ 专用）。
 *
 * 鉴权：只认管理员授权码 `Authorization: Bearer <CTA_ADMIN_TOKEN>`。
 *   - 授权码仅存在于调用方组件内存（不写 localStorage/sessionStorage/cookie/URL，
 *     不执行 console 输出，不进入任何错误消息）；
 *   - 不使用旧公开账号/Access 会话/本机审阅口令，也不读取任何 Cookie；
 *   - 服务端返回 401/403 时统一抛 auth 类错误，由页面清空所有敏感数据。
 *
 * 端点（由后端契约给出）：
 *   GET  /api/admin/contributions?status=&limit=&cursor=   -> { items, nextCursor }
 *   GET  /api/admin/contributions/:id                       -> { item, advices, decisions }
 *   POST /api/admin/contributions/:id/decision              { decision, version, reason }
 *   GET  /api/admin/messages?kind=public|private&limit=&before= -> { items, nextBefore }
 *   POST /api/admin/messages/:id/reply                      { body, idempotencyKey? }
 *   POST /api/admin/messages/private/:id/reply              { body, idempotencyKey? }
 *   POST /api/admin/messages/mail-retry                     -> { attempted, status, ... }
 *
 * 所有响应都按不可信数据处理：只取需要的字段、只做纯文本化，绝不把返回值当 HTML 或链接。
 */

import { clipPlain, contributionStatus, timeValue } from './moderationFormat.js'

export const CONTRIBUTION_ENDPOINT = '/api/admin/contributions'
export const MESSAGE_ENDPOINT = '/api/admin/messages'

const MAX_BODY_CHARS = 5000
const MAX_PRIVATE_REPLY = 2000
const MAX_IDEMPOTENCY_KEY = 128
const MAX_PROXY_BYTES = 400_000
const MAX_JSON_ITEMS = 200
const MAX_EVIDENCE_ITEMS = 20
const MAX_TEXT = 4000
const MAX_VERSION = 1_000_000_000

export class AdminAuthError extends Error {
  constructor(message, options = {}) {
    super(message)
    this.name = 'AdminAuthError'
    this.status = Number(options.status || 0)
    this.kind = options.kind || 'auth'
  }
}

export class AdminApiError extends Error {
  constructor(message, options = {}) {
    super(message)
    this.name = 'AdminApiError'
    this.status = Number(options.status || 0)
    this.kind = options.kind || 'api'
    this.code = typeof options.code === 'string' ? options.code : ''
    this.conflict = options.conflict === true
  }
}

/* ---------- 授权码 ---------- */

function isPrintableAscii(value) {
  return /^[\x20-\x7E]+$/.test(value)
}

/**
 * 校验并返回可发送的授权码；空值或不可打印字符直接抛 auth 错误。
 * 错误消息不包含授权码内容。
 */
export function normalizeAdminToken(raw) {
  const token = typeof raw === 'string' ? raw.trim() : ''
  if (!token) throw new AdminAuthError('请输入管理员授权码。')
  // 与服务端一致：CTA_ADMIN_TOKEN 至少 32 字符（且不超过 4096）。
  if (token.length < 32 || token.length > 4096) {
    throw new AdminAuthError('授权码长度不合要求，请重新输入。')
  }
  if (!isPrintableAscii(token)) {
    throw new AdminAuthError('授权码包含无法发送的字符，请重新输入。')
  }
  return token
}

/** 从任意文本中抹掉可能泄露的授权码与 Bearer 片段。 */
export function scrubSecret(text, token) {
  if (typeof text !== 'string' || !text) return ''
  let out = text
  const clean = typeof token === 'string' ? token.trim() : ''
  if (clean.length >= 8) out = out.split(clean).join('[已隐藏]')
  out = out.replace(/Authorization\s*:\s*Bearer\s+[\x21-\x7E]+/gi, 'Authorization: Bearer [已隐藏]')
  out = out.replace(/Bearer\s+[\x21-\x7E]{12,}/gi, 'Bearer [已隐藏]')
  out = out.replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F]/g, ' ')
  return out.replace(/\s+/g, ' ').trim().slice(0, 300)
}

function sanitizeServerMessage(text, token) {
  return scrubSecret(typeof text === 'string' ? text : '', token)
}

function authHeaders(token) {
  return {
    Authorization: `Bearer ${token}`,
    Accept: 'application/json'
  }
}

function jsonHeaders(token) {
  return {
    ...authHeaders(token),
    'Content-Type': 'application/json'
  }
}

function fallbackForStatus(status) {
  if (status === 400 || status === 422) return '请求内容有误，请核对后重试。'
  if (status === 401) return '管理员授权码无效或已过期，请重新输入。'
  if (status === 403) return '当前授权码无权访问管理接口。'
  if (status === 404) return '未找到对应记录或接口，请刷新后重试。'
  if (status === 409) return '记录状态或版本已变化，请刷新后再操作。'
  if (status === 413) return '提交内容过大，请精简后重试。'
  if (status === 415) return '提交格式不被接受，请刷新后重试。'
  if (status === 429) return '操作过于频繁，请稍候再试。'
  if (status >= 500) return '管理服务暂时不可用，请稍后重试。'
  return `管理服务返回错误（HTTP ${status}）。`
}

function kindForStatus(status) {
  if (status === 401 || status === 403) return 'auth'
  if (status === 409) return 'conflict'
  if (status === 400 || status === 413 || status === 415 || status === 422) return 'validation'
  if (status === 429) return 'rate'
  return 'http'
}

async function readJson(response, token) {
  let raw = ''
  try {
    raw = await response.text()
  } catch {
    throw new AdminApiError('读取管理服务响应失败，请稍后重试。', {
      status: Number(response.status) || 0,
      kind: 'invalid'
    })
  }
  if (!raw) return { data: null, raw: '' }
  if (raw.length > MAX_PROXY_BYTES) {
    throw new AdminApiError('管理服务返回内容过大，已停止解析。', {
      status: Number(response.status) || 0,
      kind: 'invalid'
    })
  }
  let data = null
  try {
    data = JSON.parse(raw)
  } catch {
    data = null
  }
  if (!response.ok) {
    let message = ''
    let code = ''
    if (data && typeof data === 'object' && !Array.isArray(data)) {
      if (typeof data.error === 'string') message = sanitizeServerMessage(data.error, token)
      if (typeof data.code === 'string' && /^[A-Za-z0-9._:-]{1,80}$/.test(data.code)) code = data.code
    }
    const status = Number(response.status) || 0
    if (!message) message = fallbackForStatus(status)
    if (status === 401 || status === 403) throw new AdminAuthError(message, { status })
    throw new AdminApiError(message, {
      status,
      code,
      kind: kindForStatus(status),
      conflict: status === 409
    })
  }
  if (raw && data === null) {
    throw new AdminApiError('管理服务返回了无法解析的内容。', {
      status: Number(response.status) || 0,
      kind: 'invalid'
    })
  }
  return { data, raw }
}

/**
 * 统一请求入口。`token` 由调用方内存持有，本模块不保存任何副本，
 * 也不通过网络以外的方式记录它。
 */
export async function adminRequest(url, { token, method = 'GET', body = null, signal = null } = {}) {
  const clean = normalizeAdminToken(token)
  const init = {
    method,
    headers: body === null ? authHeaders(clean) : jsonHeaders(clean),
    credentials: 'omit',
    cache: 'no-store',
    redirect: 'error',
    ...(signal ? { signal } : {})
  }
  if (body !== null) {
    init.body = JSON.stringify(body)
  }
  let response
  try {
    response = await fetch(url, init)
  } catch (error) {
    if (error && error.name === 'AbortError') throw error
    throw new AdminApiError('无法连接管理服务，请确认后端已启动后重试。', { kind: 'network' })
  }
  const { data } = await readJson(response, clean)
  return { status: Number(response.status) || 0, data }
}

/* ---------- 归一化：提案 ---------- */

function asText(value, max = MAX_TEXT) {
  if (value === null || value === undefined) return ''
  if (typeof value === 'string') return clipPlain(value, max)
  if (typeof value === 'number' || typeof value === 'boolean' || typeof value === 'bigint') {
    return clipPlain(String(value), max)
  }
  return ''
}

function boundedInt(value, { min = 0, max = MAX_VERSION } = {}) {
  const n = Number(value)
  if (!Number.isSafeInteger(n) || n < min || n > max) return null
  return n
}

function normalizeTarget(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const target = {
    year: boundedInt(raw.year, { min: 1900, max: 2100 }),
    level: asText(raw.level, 40),
    province: asText(raw.province, 20),
    featureId: asText(raw.featureId, 120)
  }
  if (target.year === null && !target.level && !target.province && !target.featureId) return null
  return target
}

/**
 * 值统一以“原始值 + 预览类型”承载：短文本给字符串，结构化值给有界 JSON 文本，
 * 几何仅给摘要（具体绘制交给几何对照区域）。
 */
function normalizeValue(raw) {
  if (raw === undefined) return { kind: 'missing', text: '' }
  if (raw === null) return { kind: 'null', text: '' }
  if (typeof raw === 'string') {
    const trimmed = raw.trim()
    return { kind: trimmed ? 'text' : 'empty', text: trimmed }
  }
  if (typeof raw === 'number' || typeof raw === 'boolean') {
    return { kind: 'scalar', text: String(raw) }
  }
  if (typeof raw === 'object') {
    return { kind: 'object', text: '', value: raw }
  }
  return { kind: 'empty', text: '' }
}

function normalizeEvidence(raw) {
  if (!Array.isArray(raw)) return []
  const out = []
  for (const item of raw.slice(0, MAX_EVIDENCE_ITEMS)) {
    if (!item || typeof item !== 'object' || Array.isArray(item)) continue
    const title = asText(item.title, 400)
    const locator = asText(item.locator, 200)
    // 链接只保留文本，页面不渲染可点击外链（避免引导点击未校验地址）。
    const url = asText(item.url, 2048)
    if (!title && !url) continue
    out.push({ title, url, locator })
  }
  return out
}

function normalizeContribution(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  if (raw.id === null || raw.id === undefined) return null
  const idText = typeof raw.id === 'number' ? String(raw.id) : asText(raw.id, 64)
  if (!idText || !/^[A-Za-z0-9._:-]{1,64}$/.test(idText)) return null
  return {
    id: idText,
    kind: asText(raw.kind, 40),
    origin: asText(raw.origin, 40),
    status: contributionStatus(raw.status),
    statusRaw: asText(raw.status, 40),
    target: normalizeTarget(raw.target),
    field: asText(raw.field, 40),
    newValue: normalizeValue(raw.newValue),
    baseline: normalizeValue(raw.baseline),
    reason: asText(raw.reason, MAX_TEXT),
    evidence: normalizeEvidence(raw.evidence),
    // 版本从 0 开始（新条目），0 是合法值，不能当作“缺失”。
    version: boundedInt(raw.version),
    legacy: raw.legacy === true,
    legacyIntakeId: asText(raw.legacyIntakeId, 64),
    adviceCount: boundedInt(raw.adviceCount, { min: 0, max: 10000 }),
    decisionCount: boundedInt(raw.decisionCount, { min: 0, max: 10000 }),
    createdAt: asText(raw.createdAt, 40),
    updatedAt: asText(raw.updatedAt, 40)
  }
}

function normalizeAdvice(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  return {
    advice: asText(raw.advice, 80),
    confidence: Number.isFinite(Number(raw.confidence)) ? Number(raw.confidence) : null,
    rationale: asText(raw.rationale, MAX_TEXT),
    evidence: normalizeEvidence(raw.evidence),
    agentLabel: asText(raw.agentLabel, 160),
    createdAt: asText(raw.createdAt, 40)
  }
}

function normalizeDecision(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  return {
    decision: asText(raw.decision, 40),
    actorRole: asText(raw.actorRole, 40),
    expectedVersion: boundedInt(raw.expectedVersion),
    reason: asText(raw.reason, MAX_TEXT),
    createdAt: asText(raw.createdAt, 40),
    previousStatus: asText(raw.previousStatus, 40),
    newStatus: asText(raw.newStatus, 40)
  }
}

function normalizeContactStatus(raw) {
  const key = typeof raw === 'string' ? raw.trim().toLowerCase() : ''
  return key === 'present' || key === 'missing' ? key : 'unknown'
}

function normalizeCursor(raw) {
  if (typeof raw !== 'string') return ''
  if (!raw) return ''
  // 服务端游标是 base64url（`createdAt\nid`），可能长于 128 字符。
  if (!/^[A-Za-z0-9_-]{1,512}$/.test(raw)) return ''
  return raw
}

export function parseContributionList(payload) {
  const data = payload && typeof payload === 'object' && !Array.isArray(payload) ? payload : {}
  const rawItems = Array.isArray(data.items) ? data.items : []
  const items = []
  for (const raw of rawItems.slice(0, MAX_JSON_ITEMS)) {
    const item = normalizeContribution(raw)
    if (item) items.push(item)
  }
  return { items, nextCursor: normalizeCursor(data.nextCursor) }
}

export function parseContributionDetail(payload) {
  const data = payload && typeof payload === 'object' && !Array.isArray(payload) ? payload : {}
  const item = normalizeContribution(data.item)
  const advices = Array.isArray(data.advices)
    ? data.advices.map(normalizeAdvice).filter(Boolean).slice(0, MAX_JSON_ITEMS)
    : []
  const decisions = Array.isArray(data.decisions)
    ? data.decisions.map(normalizeDecision).filter(Boolean).slice(0, MAX_JSON_ITEMS)
    : []
  return { item, advices, decisions, contactStatus: normalizeContactStatus(data.contactStatus) }
}

/** 联系方式（仅管理员读取，服务端会记录一次审计）。 */
export function parseContactPayload(payload) {
  const data = payload && typeof payload === 'object' && !Array.isArray(payload) ? payload : {}
  const raw = data.contact && typeof data.contact === 'object' && !Array.isArray(data.contact)
    ? data.contact
    : null
  return {
    contact: raw
      ? { username: asText(raw.username, 80), email: asText(raw.email, 254) }
      : null,
    contactStatus: normalizeContactStatus(data.contactStatus)
  }
}

/* ---------- API 调用 ---------- */

function buildQuery(params) {
  const search = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) {
    if (value === null || value === undefined || value === '') continue
    search.set(key, String(value))
  }
  const text = search.toString()
  return text ? `?${text}` : ''
}

export const CONTRIBUTION_KINDS = Object.freeze(['attribute', 'geometry', 'topology', 'message'])

export async function listContributions({ token, status = 'pending', kind = '', limit = 20, cursor = '', signal } = {}) {
  let kindParam = ''
  if (typeof kind === 'string' && kind.trim()) {
    const value = kind.trim().toLowerCase()
    if (!CONTRIBUTION_KINDS.includes(value)) {
      throw new AdminApiError('提案类型筛选无效。', { kind: 'validation' })
    }
    kindParam = value
  }
  const url = `${CONTRIBUTION_ENDPOINT}${buildQuery({ status, kind: kindParam, limit, cursor })}`
  const { data } = await adminRequest(url, { token, signal })
  return parseContributionList(data)
}

export async function getContribution({ token, id, signal } = {}) {
  const idText = typeof id === 'string' ? id : String(id ?? '')
  if (!/^[A-Za-z0-9._:-]{1,64}$/.test(idText)) {
    throw new AdminApiError('提案编号无效。', { kind: 'validation' })
  }
  const { data } = await adminRequest(`${CONTRIBUTION_ENDPOINT}/${encodeURIComponent(idText)}`, {
    token,
    signal
  })
  return parseContributionDetail(data)
}

/** 读取提案联系方式（管理员专用；服务端审计，页面按需脱敏展示）。 */
export async function getContributionContact({ token, id, signal } = {}) {
  const idText = typeof id === 'string' ? id : String(id ?? '')
  if (!/^[A-Za-z0-9._:-]{1,64}$/.test(idText)) {
    throw new AdminApiError('提案编号无效。', { kind: 'validation' })
  }
  const { data } = await adminRequest(`${CONTRIBUTION_ENDPOINT}/${encodeURIComponent(idText)}/contact`, {
    token,
    signal
  })
  return parseContactPayload(data)
}

export async function submitDecision({ token, id, decision, version, reason, signal } = {}) {
  const idText = typeof id === 'string' ? id : String(id ?? '')
  if (!/^[A-Za-z0-9._:-]{1,64}$/.test(idText)) {
    throw new AdminApiError('提案编号无效。', { kind: 'validation' })
  }
  if (!['approve', 'reject', 'revert'].includes(decision)) {
    throw new AdminApiError('审核动作无效。', { kind: 'validation' })
  }
  // 版本从 0 开始（新建条目 version=0），必须接受 0；仅拒绝非法值。
  const versionNumber = boundedInt(version)
  if (versionNumber === null) {
    throw new AdminApiError('缺少有效版本号，请刷新后重试。', { kind: 'validation' })
  }
  const reasonText = typeof reason === 'string' ? reason.trim() : ''
  if (!reasonText) throw new AdminApiError('请填写审核理由。', { kind: 'validation' })
  if (reasonText.length > 1000) throw new AdminApiError('审核理由请控制在 1000 字以内。', { kind: 'validation' })
  const { data } = await adminRequest(`${CONTRIBUTION_ENDPOINT}/${encodeURIComponent(idText)}/decision`, {
    token,
    method: 'POST',
    body: { decision, version: versionNumber, reason: reasonText },
    signal
  })
  const payload = data && typeof data === 'object' && !Array.isArray(data) ? data : {}
  return { item: normalizeContribution(payload.item) }
}

export async function mailRetry({ token, signal } = {}) {
  const { data } = await adminRequest(`${MESSAGE_ENDPOINT}/mail-retry`, {
    token,
    method: 'POST',
    body: {},
    signal
  })
  const payload = data && typeof data === 'object' && !Array.isArray(data) ? data : {}
  return {
    attempted: payload.attempted === true,
    status: asText(payload.status, 40),
    reason: asText(payload.reason, 40),
    errorCode: asText(payload.errorCode, 100),
    attempt: boundedInt(payload.attempt)
  }
}

/* ---------- 归一化：留言 ---------- */

function normalizeReplyRecord(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const idRaw = raw.replyId ?? raw.id
  const idText = idRaw === null || idRaw === undefined ? '' : String(idRaw)
  const body = asText(raw.body, MAX_BODY_CHARS)
  if (!body) return null
  return {
    id: /^[A-Za-z0-9._:-]{1,80}$/.test(idText) ? idText : '',
    body,
    author: asText(raw.author, 80),
    createdAt: asText(raw.createdAt, 40),
    mailStatus: asText(raw.mailStatus, 30),
    mailAttemptCount: boundedInt(raw.mailAttemptCount, { min: 0, max: 100 }) ?? 0,
    time: timeValue(raw.createdAt)
  }
}

function normalizeFile(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const name = asText(raw.name, 240)
  if (!name) return null
  const size = boundedInt(raw.size, { min: 0, max: Number.MAX_SAFE_INTEGER })
  return { name, size }
}

function normalizePublicMessage(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const idRaw = raw.id
  if (idRaw === null || idRaw === undefined) return null
  const idText = String(idRaw)
  if (!/^[A-Za-z0-9._:-]{1,80}$/.test(idText)) return null
  const body = asText(raw.body, MAX_BODY_CHARS)
  if (!body) return null
  const replies = Array.isArray(raw.replies) ? raw.replies : (raw.reply ? [raw.reply] : [])
  return {
    kind: 'public',
    id: idText,
    sourceKey: asText(raw.sourceKey, 128),
    body,
    author: asText(raw.author, 80),
    username: asText(raw.username, 80),
    email: asText(raw.email, 254),
    source: asText(raw.source, 1200),
    time: asText(raw.time, 60),
    createdAt: asText(raw.createdAt, 40),
    status: asText(raw.status, 40),
    replies: replies.map((r) => normalizeReplyRecord(r)).filter(Boolean).slice(0, 50),
    timeValue: timeValue(raw.createdAt || raw.time)
  }
}

function normalizePrivateClue(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const idRaw = raw.id
  const idText = idRaw === null || idRaw === undefined ? '' : String(idRaw)
  if (!/^[1-9][0-9]{0,15}$/.test(idText)) return null
  const description = asText(raw.description, MAX_BODY_CHARS)
  if (!description) return null
  const replies = Array.isArray(raw.replies) ? raw.replies : []
  return {
    kind: 'private',
    id: idText,
    description,
    source: asText(raw.source, 1200),
    year: boundedInt(raw.year, { min: 1900, max: 2100 }),
    level: asText(raw.level, 40),
    province: asText(raw.province, 40),
    featureId: asText(raw.featureId, 120),
    name: asText(raw.name, 240),
    status: asText(raw.status, 40),
    reviewReason: asText(raw.reviewReason, MAX_TEXT),
    createdAt: asText(raw.createdAt, 40),
    file: normalizeFile(raw.file),
    username: asText(raw.username, 80),
    email: asText(raw.email, 254),
    replies: replies.map((r) => normalizeReplyRecord(r)).filter(Boolean).slice(0, 50),
    timeValue: timeValue(raw.createdAt)
  }
}

export function parseMessageList(payload, kind = 'public') {
  const data = payload && typeof payload === 'object' && !Array.isArray(payload) ? payload : {}
  const rawItems = Array.isArray(data.items) ? data.items : []
  const items = []
  for (const raw of rawItems.slice(0, MAX_JSON_ITEMS)) {
    const item = kind === 'private' ? normalizePrivateClue(raw) : normalizePublicMessage(raw)
    if (item) items.push(item)
  }
  const nextBefore = boundedInt(data.nextBefore, { min: 1, max: Number.MAX_SAFE_INTEGER })
  return { items, nextBefore }
}

export async function listMessages({ token, kind = 'public', limit = 50, before = null, signal } = {}) {
  if (kind !== 'public' && kind !== 'private') {
    throw new AdminApiError('留言分类无效。', { kind: 'validation' })
  }
  const url = `${MESSAGE_ENDPOINT}${buildQuery({ kind, limit, before })}`
  const { data } = await adminRequest(url, { token, signal })
  return parseMessageList(data, kind)
}

/**
 * 回复留言：公开留言走 `/messages/:id/reply`，私密线索走 `/messages/private/:id/reply`。
 * 幂等键可显式给出；缺省时不发送（由服务端按正文明文摘要派生）。
 */
export async function submitReply({ token, kind = 'public', id, body, idempotencyKey = '', signal } = {}) {
  const idText = typeof id === 'string' ? id : String(id ?? '')
  const privateReply = kind === 'private'
  const pattern = privateReply ? /^[1-9][0-9]{0,15}$/ : /^[A-Za-z0-9._:-]{1,80}$/
  if (!pattern.test(idText)) {
    throw new AdminApiError('留言编号无效。', { kind: 'validation' })
  }
  const text = typeof body === 'string' ? body.trim() : ''
  const limit = privateReply ? MAX_PRIVATE_REPLY : MAX_BODY_CHARS
  if (!text) throw new AdminApiError('请填写回复内容。', { kind: 'validation' })
  if (text.length > limit) {
    throw new AdminApiError(`回复内容请控制在 ${limit} 字以内。`, { kind: 'validation' })
  }
  let key = ''
  if (typeof idempotencyKey === 'string' && idempotencyKey.trim()) {
    key = idempotencyKey.trim()
    if (key.length > MAX_IDEMPOTENCY_KEY || /[\u0000-\u001F\u007F]/.test(key)) {
      throw new AdminApiError('幂等键无效。', { kind: 'validation' })
    }
  }
  const path = privateReply
    ? `${MESSAGE_ENDPOINT}/private/${encodeURIComponent(idText)}/reply`
    : `${MESSAGE_ENDPOINT}/${encodeURIComponent(idText)}/reply`
  const payload = key ? { body: text, idempotencyKey: key } : { body: text }
  const { data, status } = await adminRequest(path, {
    token,
    method: 'POST',
    body: payload,
    signal
  })
  const result = data && typeof data === 'object' && !Array.isArray(data) ? data : {}
  return {
    httpStatus: status,
    replySourceKey: asText(result.replySourceKey, 128),
    replyId: asText(result.replyId, 80),
    idempotentReplay: result.idempotentReplay === true,
    mailQueued: result.mailQueued === true,
    mailStatus: result.mail && typeof result.mail === 'object' ? asText(result.mail.status, 40) : ''
  }
}

/** 测试与页面共用的常量（避免魔术数字散落）。 */
export const MODERATION_LIMITS = Object.freeze({
  MAX_BODY_CHARS,
  MAX_PRIVATE_REPLY,
  MAX_IDEMPOTENCY_KEY,
  MAX_PROXY_BYTES
})
