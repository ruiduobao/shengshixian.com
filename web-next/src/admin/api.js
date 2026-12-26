/*
 * 管理员发布后台 owner-only API 客户端（/admin/ 页面专用）。
 *
 * 与 815/517/5c3 已回小候选对齐的真实端点：
 *   GET  /api/owner-admin/session
 *     200 -> { ok: true, owner: true, provider: 'github', elevated: boolean, expiresAt: string|null }
 *     401 -> code owner_admin_login_required（匿名/会话失效）
 *     403 -> code owner_admin_forbidden（非 owner 账号/身份不匹配）
 *     503 -> code owner_admin_unavailable
 *   POST /api/owner-admin/verify     body 仅一个管理员口令字段
 *     200 -> { ok: true, owner: true, elevated: true, expiresAt } + Set-Cookie 提权 cookie
 *     403 -> code owner_admin_verify_failed（口令错误）；429 rate_limited
 *   POST /api/owner-admin/logout     -> 200 { ok: true }，清提权 cookie
 *   GET  /api/admin/publish?status=all
 *     200 -> { owner: true, unlocked: true, items: [...] }
 *   POST /api/admin/publish/decision body 仅 { id, version, decision: 'approve' | 'reject' }
 *     200 -> { item }；409 conflict / baseline_conflict；403 self_review
 *   POST /api/admin/publish/credential body 仅 { id, version }
 *     200 -> { ok: true, credential: { schema, credential_id, token, scheme,
 *              job_id, proposal_id, proposal_kind, version, origin, issued_at,
 *              expires_at, ttl_seconds } }
 *     重新签发会吊销该 job/version 先前凭据；token 只在调用方内存中用于转存
 *     受保护文件，不写入 DOM/存储/URL/console。
 *
 * 安全边界：
 *   - 权限只由服务端判定；前端绝不按用户名或 display name 猜测管理员身份。
 *   - 管理员口令只存在调用方组件内存中，不写存储、不进 URL、不打印到 console。
 *   - 发布命令只由服务端生成并在页面只读展示/复制；本模块不拼接、不执行命令，
 *     也不调用任何“读回成功”接口：是否 published 只认服务端 GET 返回的状态与证明。
 *   - 固定命令文本若意外夹带凭据 token 会被丢弃，不进入页面展示。
 *   - 发布核验只采用服务端真实 worker 校验后的 verification 结果。
 *   - 列表只取审核所需字段：before/after、reason（审核依据）、source（出处）、
 *     validation/evidence/verification；不读取/展示 owner、邮箱等账号标识。
 */

const OWNER_ADMIN_PATHS = Object.freeze({
  session: '/api/owner-admin/session',
  verify: '/api/owner-admin/verify',
  logout: '/api/owner-admin/logout',
  publish: '/api/admin/publish'
})
const ALLOWED_DECISIONS = new Set(['approve', 'reject'])
const STATUS_ALIASES = new Map([
  ['saved', 'saved'],
  ['draft', 'saved'],
  ['pending', 'pending'],
  ['failed', 'failed'],
  ['validation_failed', 'failed'],
  ['check_failed', 'failed'],
  ['invalid', 'failed'],
  ['approved_pending_publish', 'approved_pending_publish'],
  ['approved', 'approved_pending_publish'],
  ['accepted', 'approved_pending_publish'],
  ['published', 'published'],
  ['rejected', 'rejected']
])
const CODE_KINDS = new Map([
  ['login_required', 'login'],
  ['owner_admin_login_required', 'login'],
  ['owner_only', 'owner'],
  ['owner_admin_forbidden', 'owner'],
  ['owner_admin_elevation_required', 'credential'],
  ['owner_admin_verify_failed', 'credential'],
  ['admin_secret_required', 'credential'],
  ['rate_limited', 'rate'],
  ['conflict', 'conflict'],
  ['version_conflict', 'conflict'],
  ['baseline_conflict', 'conflict'],
  ['self_review', 'self_review'],
  ['invalid_request', 'validation'],
  ['service_unavailable', 'http'],
  ['owner_admin_unavailable', 'http']
])
const MAX_COMMAND_TEXT = 4000
const MAX_MESSAGE = 400
const MAX_DETAIL_TEXT = 1200
const CREDENTIAL_TOKEN_RE = /^ctap1_[A-Za-z0-9_-]{40,120}$/
const CREDENTIAL_LEAK_RE = /ctap1_[A-Za-z0-9_-]{20,}|Authorization\s*:\s*Bearer/i

export class AdminApiError extends Error {
  constructor(message, options = {}) {
    super(message)
    this.name = 'AdminApiError'
    this.status = Number(options.status || 0)
    this.kind = options.kind || 'api'
    this.code = typeof options.code === 'string' ? options.code : ''
  }
}

function clip(value, max) {
  if (value === null || value === undefined) return ''
  const text = typeof value === 'string' ? value : String(value)
  return text.length > max ? `${text.slice(0, max)}…` : text
}

function sanitizeMessage(text) {
  if (typeof text !== 'string') return ''
  return text
    .replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F]/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
    .slice(0, MAX_MESSAGE)
}

function fallbackForStatus(status) {
  if (status === 400 || status === 422) return '请求内容有误，请核对后重试。'
  if (status === 401) return '管理员权限不足：请使用已授权的管理员凭据。'
  if (status === 403) return '当前账号无权使用管理后台。'
  if (status === 404) return '未找到管理后台接口。'
  if (status === 409) return '提案状态或版本已发生变化，请刷新最新状态后再试。'
  if (status === 429) return '操作过于频繁，请稍候再试。'
  if (status >= 500) return '管理后台服务暂时不可用，请稍后重试。'
  return `管理后台服务返回错误（HTTP ${status}）。`
}

function kindForResponse(status, code, message) {
  if (CODE_KINDS.has(code)) return CODE_KINDS.get(code)
  if (status === 401) return /密码|口令/.test(message) ? 'credential' : 'login'
  if (status === 403) return /密码|口令/.test(message) ? 'credential' : 'owner'
  if (status === 429) return 'rate'
  if (status === 409) return 'conflict'
  if (status === 400 || status === 422) return 'validation'
  return 'http'
}

function errorFromPayload(status, data, rawText) {
  let message = ''
  let code = ''
  if (data && typeof data === 'object' && !Array.isArray(data)) {
    if (typeof data.error === 'string') message = sanitizeMessage(data.error)
    if (typeof data.code === 'string' && /^[A-Za-z0-9._:-]{1,64}$/.test(data.code)) code = data.code
  }
  if (!message) message = sanitizeMessage(rawText)
  if (!message) message = fallbackForStatus(status)
  const kind = kindForResponse(status, code, message)
  if (kind === 'login') message = fallbackForStatus(401)
  return new AdminApiError(message, { status, code, kind })
}

async function requestJson(url, options = {}, fetchImpl) {
  const doFetch = typeof fetchImpl === 'function' ? fetchImpl : (input, init) => fetch(input, init)
  let response
  try {
    response = await doFetch(url, options)
  } catch (error) {
    if (error && error.name === 'AbortError') throw error
    throw new AdminApiError('无法连接管理后台服务，请稍后重试。', { kind: 'network' })
  }

  let raw = ''
  try {
    raw = await response.text()
  } catch {
    if (!response.ok) throw errorFromPayload(Number(response.status) || 0, null, '')
    throw new AdminApiError('读取管理后台响应失败，请稍后重试。', {
      status: Number(response.status) || 0,
      kind: 'invalid'
    })
  }

  let data = null
  if (raw && raw.length <= 200_000) {
    try {
      data = JSON.parse(raw)
    } catch {
      data = null
    }
  }

  if (!response.ok) throw errorFromPayload(Number(response.status) || 0, data, raw)

  if (!data || typeof data !== 'object' || Array.isArray(data)) {
    throw new AdminApiError('管理后台返回了无法解析的内容。', {
      status: Number(response.status) || 0,
      kind: 'invalid'
    })
  }
  if (typeof data.error === 'string' && data.error.trim()) {
    throw new AdminApiError(sanitizeMessage(data.error), {
      status: Number(response.status) || 0,
      kind: 'api'
    })
  }
  return data
}

function normalizeStatus(raw) {
  const value = typeof raw === 'string' ? raw.trim().toLowerCase() : ''
  return STATUS_ALIASES.get(value) || 'unknown'
}

function normalizeChecks(rawChecks) {
  if (!Array.isArray(rawChecks)) return []
  const checks = []
  for (const entry of rawChecks.slice(0, 30)) {
    if (!entry || typeof entry !== 'object' || Array.isArray(entry)) continue
    const name = clip(entry.label ?? entry.name ?? entry.code ?? '检查项', 80)
    const ok = entry.ok === true ? true : entry.ok === false ? false : null
    const message = clip(entry.message ?? entry.detail ?? '', MAX_MESSAGE)
    if (!name && !message) continue
    checks.push({ name: name || '检查项', ok, message })
  }
  return checks
}

function normalizeValidation(raw, rawItem) {
  const source = raw !== undefined ? raw : rawItem?.validation_report
  if (typeof source === 'boolean') return { ok: source, message: '', checks: [] }
  if (Array.isArray(source)) {
    const checks = normalizeChecks(source)
    const hasFailure = checks.some(check => check.ok === false)
    return { ok: checks.length ? !hasFailure : null, message: '', checks }
  }
  if (source && typeof source === 'object') {
    const ok = source.ok === true ? true : source.ok === false ? false : null
    const checks = normalizeChecks(source.checks)
    const message = clip(source.message ?? source.detail ?? source.error ?? '', MAX_MESSAGE)
    return { ok, message, checks }
  }
  if (normalizeStatus(rawItem?.status) === 'failed') {
    return { ok: false, message: '本地发布校验失败，未改有效版', checks: [] }
  }
  return { ok: null, message: '', checks: [] }
}

function normalizeCommand(raw, id, version) {
  if (raw === null || raw === undefined) return null
  let text = ''
  let proposalId = id
  let commandVersion = version
  if (typeof raw === 'string') {
    text = raw
  } else if (typeof raw === 'object' && !Array.isArray(raw)) {
    const candidate = raw.text ?? raw.command ?? raw.cmd
    if (typeof candidate === 'string') text = candidate
    if (raw.proposalId !== undefined && raw.proposalId !== null) proposalId = raw.proposalId
    if (raw.version !== undefined && raw.version !== null) commandVersion = raw.version
  }
  text = clip(text, MAX_COMMAND_TEXT).trim()
  if (!text || CREDENTIAL_LEAK_RE.test(text)) return null
  return { text, proposalId, version: commandVersion }
}

function normalizePublicationBinding(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const jobVersion = Number(raw.jobVersion ?? raw.job_version)
  const binding = {
    schema: clip(raw.schema ?? '', 80),
    jobId: clip(raw.jobId ?? raw.job_id ?? '', 128),
    jobVersion: Number.isSafeInteger(jobVersion) && jobVersion >= 0 ? jobVersion : null,
    exportDigestSha256: clip(raw.exportDigestSha256 ?? raw.export_digest_sha256 ?? '', 120),
    baseRootVersion: clip(raw.baseRootVersion ?? raw.base_root_version ?? '', 120),
    baseActiveVersion: clip(raw.baseActiveVersion ?? raw.base_active_version ?? '', 120),
    parentVersion: clip(raw.parentVersion ?? raw.parent_version ?? '', 120),
    scopeKey: clip(raw.scopeKey ?? raw.scope_key ?? '', 80),
    manifestSha256: clip(raw.manifestSha256 ?? raw.manifest_sha256 ?? '', 120),
    patchCollectionSha256: clip(raw.patchCollectionSha256 ?? raw.patch_collection_sha256 ?? '', 120)
  }
  return Object.values(binding).some(Boolean) ? binding : null
}

function normalizeVerificationFeatures(rawFeatures) {
  if (!Array.isArray(rawFeatures)) return []
  const out = []
  for (const entry of rawFeatures.slice(0, 256)) {
    if (!entry || typeof entry !== 'object' || Array.isArray(entry)) continue
    const featureId = clip(entry.featureId ?? entry.feature_id ?? '', 128).trim()
    if (!featureId) continue
    out.push({
      featureId,
      geometrySha256: clip(entry.geometrySha256 ?? entry.geometry_sha256 ?? '', 120),
      searchRowHash: clip(entry.searchRowHash ?? entry.search_row_hash ?? '', 120)
    })
  }
  return out
}

function normalizeVerification(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const ok = raw.ok === true ? true : raw.ok === false ? false : null
  const generation = Number(raw.generation)
  const rawPublication = raw.publicationBinding ?? raw.publication_binding ?? raw.publication ?? null
  return {
    ok,
    message: clip(raw.message ?? raw.detail ?? raw.error ?? '', MAX_MESSAGE),
    checkedAt: clip(raw.checkedAt ?? raw.checked_at ?? '', 80),
    publishedAt: clip(raw.publishedAt ?? raw.published_at ?? '', 80),
    failedAt: clip(raw.failedAt ?? raw.failed_at ?? '', 80),
    revision: clip(raw.revision ?? raw.rootRevision ?? raw.root_revision ?? '', 80),
    generation: Number.isSafeInteger(generation) && generation >= 0 ? generation : null,
    activeVersion: clip(raw.activeVersion ?? raw.active_version ?? '', 120),
    rootVersion: clip(raw.rootVersion ?? raw.root_version ?? '', 120),
    featureHash: clip(raw.featureHash ?? raw.feature_hash ?? '', 120),
    readbackSha256: clip(raw.readbackSha256 ?? raw.readback_sha256 ?? '', 120),
    searchRowHash: clip(raw.searchRowHash ?? raw.search_row_hash ?? '', 120),
    exportDigestSha256: clip(raw.exportDigestSha256 ?? raw.export_digest_sha256 ?? '', 120),
    updateManifestSha256: clip(raw.updateManifestSha256 ?? raw.update_manifest_sha256 ?? raw.manifestSha256 ?? raw.manifest_sha256 ?? '', 120),
    expectedBaseRootVersion: clip(raw.expectedBaseRootVersion ?? raw.expected_base_root_version ?? '', 120),
    expectedBaseActiveVersion: clip(raw.expectedBaseActiveVersion ?? raw.expected_base_active_version ?? '', 120),
    publicationBinding: normalizePublicationBinding(rawPublication),
    features: normalizeVerificationFeatures(raw.features),
    failureCode: clip(raw.failureCode ?? raw.failure_code ?? '', 80)
  }
}

function textOf(value) {
  if (value === null || value === undefined) return ''
  if (typeof value === 'string') return clip(value, MAX_DETAIL_TEXT)
  if (typeof value === 'number' || typeof value === 'boolean') return String(value)
  try {
    return clip(JSON.stringify(value), MAX_DETAIL_TEXT)
  } catch {
    return ''
  }
}

// Parse the backend topology before/after projection without guessing any
// geometry: each side is a JSON array of {id, before|after}. Keeping every id
// lets the page present the complete multi-target collection even when the
// aggregate before/after string is long.
function parseTargetSide(value) {
  if (typeof value !== 'string') return null
  const trimmed = value.trim()
  if (!trimmed.startsWith('[')) return null
  let parsed
  try { parsed = JSON.parse(trimmed) } catch { return null }
  if (!Array.isArray(parsed)) return null
  const entries = []
  for (const entry of parsed) {
    if (!entry || typeof entry !== 'object' || Array.isArray(entry)) return null
    const rawId = entry.id
    if (typeof rawId !== 'string' && typeof rawId !== 'number') return null
    const id = String(rawId).trim()
    if (!id) return null
    entries.push({ id, value: entry.before ?? entry.beforeValue ?? entry.oldValue ?? null, after: entry.after ?? entry.afterValue ?? entry.newValue ?? null })
  }
  return entries
}

function extractTargetCollection(oldRaw, newRaw) {
  const oldEntries = parseTargetSide(oldRaw)
  const newEntries = parseTargetSide(newRaw)
  if (!oldEntries && !newEntries) return []
  const ids = []
  const seen = new Set()
  for (const entry of [...(oldEntries || []), ...(newEntries || [])]) {
    if (!seen.has(entry.id)) { seen.add(entry.id); ids.push(entry.id) }
  }
  if (ids.length < 2) return []
  const oldById = new Map((oldEntries || []).map(entry => [entry.id, entry.value]))
  const newById = new Map((newEntries || []).map(entry => [entry.id, entry.after]))
  return ids.map(id => ({
    id,
    oldValue: textOf(oldById.get(id)),
    newValue: textOf(newById.get(id))
  }))
}

// 只提取审核放行所需的具体修改、依据与出处；绝不读取/展示 owner、邮箱等账号标识。
// 与 517 v2 对齐：before/after/beforeTruncated/afterTruncated 顶层字段；
// reason/source 为待 517 暴露的 owner-only 字段；也兼容 details/oldValue/newValue 命名。
function normalizeReviewDetail(raw) {
  const explicit = raw.details ?? raw.reviewDetail ?? null
  const nested = explicit && typeof explicit === 'object' && !Array.isArray(explicit) ? explicit : null
  const source = nested || raw
  const field = clip(source.field ?? raw.field ?? raw.summary ?? '', 80)
  const rawOld = source.oldValue ?? source.old_value ?? source.before
  const rawNew = source.newValue ?? source.new_value ?? source.after
  const oldValue = textOf(rawOld)
  const newValue = textOf(rawNew)
  const targets = extractTargetCollection(rawOld, rawNew)
  const reason = textOf(source.reason ?? source.reviewReason)
  const basis = textOf(source.source ?? source.provenance ?? source.basis)
  const beforeTruncated = Boolean(source.beforeTruncated ?? source.before_truncated ?? raw.beforeTruncated)
  const afterTruncated = Boolean(source.afterTruncated ?? source.after_truncated ?? raw.afterTruncated)
  const hasChange = nested
    ? Boolean(oldValue || newValue || targets.length)
    : Boolean(Object.hasOwn(raw, 'before') || Object.hasOwn(raw, 'after') || oldValue || newValue || targets.length)
  if (!hasChange && !reason && !basis) return null
  return { field, oldValue, newValue, targets, reason, source: basis, beforeTruncated, afterTruncated, hasChange }
}

function normalizeItem(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const id = raw.id
  if (id === null || id === undefined || (typeof id !== 'string' && typeof id !== 'number')) return null
  const idText = String(id).trim()
  if (!idText) return null
  const rawVersion = raw.version
  const version = Number.isSafeInteger(Number(rawVersion)) && Number(rawVersion) >= 0 ? Number(rawVersion) : null
  const status = normalizeStatus(raw.status)
  const rawChecks = raw.validation?.checks ?? raw.checks
  const validation = normalizeValidation(raw.validation, raw)
  if (raw.validation === undefined && Array.isArray(rawChecks)) {
    const checks = normalizeChecks(rawChecks)
    const hasFailure = checks.some(check => check.ok === false)
    validation.checks = checks
    if (validation.ok === null && checks.length) validation.ok = !hasFailure
  }
  return {
    id,
    idText,
    kind: clip(raw.kind ?? raw.type ?? '', 40),
    version,
    status,
    statusRaw: clip(raw.status ?? '', 60),
    year: clip(raw.year ?? '', 16),
    level: clip(raw.level ?? '', 40),
    province: clip(raw.province ?? '', 40),
    title: clip(raw.title ?? raw.name ?? '', 160),
    summary: clip(raw.summary ?? raw.featureId ?? '', 240),
    updatedAt: clip(raw.updatedAt ?? raw.updated_at ?? raw.createdAt ?? '', 80),
    validation,
    command: normalizeCommand(raw.command ?? raw.publish_command, id, version),
    verification: normalizeVerification(raw.verification ?? raw.readback ?? raw.evidence),
    reviewDetail: normalizeReviewDetail(raw)
  }
}

function normalizeItems(data) {
  const rawList = Array.isArray(data) ? data : Array.isArray(data?.items) ? data.items : null
  if (!rawList) {
    throw new AdminApiError('管理后台返回的数据格式不正确（缺少 items 列表）。', { status: 200, kind: 'invalid' })
  }
  return rawList.map(normalizeItem).filter(Boolean)
}

export async function fetchOwnerSession({ signal, fetchImpl } = {}) {
  const data = await requestJson(
    OWNER_ADMIN_PATHS.session,
    {
      method: 'GET',
      headers: { Accept: 'application/json' },
      credentials: 'same-origin',
      cache: 'no-store',
      signal
    },
    fetchImpl
  )
  if (data.ok !== true || data.owner !== true) {
    throw new AdminApiError('当前账号不是管理员。', { status: 403, kind: 'owner' })
  }
  return {
    owner: true,
    elevated: data.elevated === true,
    expiresAt: typeof data.expiresAt === 'string' && data.expiresAt ? data.expiresAt : null
  }
}

export async function verifyOwnerCredential({ password, signal, fetchImpl } = {}) {
  if (typeof password !== 'string' || !password.trim()) {
    throw new AdminApiError('请输入管理员口令。', { kind: 'validation' })
  }
  if (password.length > 1024 || /[\r\n]/.test(password)) {
    throw new AdminApiError('管理员口令格式无效。', { kind: 'validation' })
  }
  const data = await requestJson(
    OWNER_ADMIN_PATHS.verify,
    {
      method: 'POST',
      headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
      credentials: 'same-origin',
      cache: 'no-store',
      body: JSON.stringify({ password }),
      signal
    },
    fetchImpl
  )
  if (data.ok !== true || data.owner !== true || data.elevated !== true) {
    throw new AdminApiError('管理员验证未通过，请重试。', { status: 403, kind: 'credential' })
  }
  return {
    owner: true,
    elevated: true,
    expiresAt: typeof data.expiresAt === 'string' && data.expiresAt ? data.expiresAt : null
  }
}

export async function logoutOwnerAdmin({ signal, fetchImpl } = {}) {
  const data = await requestJson(
    OWNER_ADMIN_PATHS.logout,
    {
      method: 'POST',
      headers: { Accept: 'application/json' },
      credentials: 'same-origin',
      cache: 'no-store',
      signal
    },
    fetchImpl
  )
  if (data.ok === false) {
    throw new AdminApiError('清除管理员验证失败，请稍后重试。', { kind: 'http' })
  }
  return { ok: true }
}

export async function loadAdminPublish({ status = 'all', signal, fetchImpl } = {}) {
  const query = status && status !== 'all' ? `?status=${encodeURIComponent(status)}` : '?status=all'
  const data = await requestJson(
    `${OWNER_ADMIN_PATHS.publish}${query}`,
    {
      method: 'GET',
      headers: { Accept: 'application/json' },
      credentials: 'same-origin',
      cache: 'no-store',
      signal
    },
    fetchImpl
  )
  if (data.owner !== true) {
    throw new AdminApiError('当前账号不是管理员。', { status: 403, kind: 'owner' })
  }
  if (data.unlocked === false) {
    throw new AdminApiError('需要后台密码验证。', { status: 403, kind: 'credential' })
  }
  return {
    owner: true,
    unlocked: true,
    items: normalizeItems(data)
  }
}

export async function decideAdminItem({ id, version, decision, signal, fetchImpl } = {}) {
  const idText = typeof id === 'number' ? String(id) : typeof id === 'string' ? id.trim() : ''
  if (!idText) throw new AdminApiError('缺少提案 ID，无法提交决定。', { kind: 'validation' })
  if (!Number.isSafeInteger(version) || version < 0) {
    throw new AdminApiError('缺少最新版本号，请刷新后重试。', { kind: 'validation' })
  }
  if (!ALLOWED_DECISIONS.has(decision)) {
    throw new AdminApiError('不支持的操作。', { kind: 'validation' })
  }
  const data = await requestJson(
    `${OWNER_ADMIN_PATHS.publish}/decision`,
    {
      method: 'POST',
      headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
      credentials: 'same-origin',
      cache: 'no-store',
      body: JSON.stringify({ id, version, decision }),
      signal
    },
    fetchImpl
  )
  const item = normalizeItem(data.item ?? data.proposal ?? null)
  if (!item) {
    throw new AdminApiError('管理后台返回的决定结果格式不正确，请刷新确认状态。', { status: 200, kind: 'invalid' })
  }
  return item
}

export async function issuePublishCredential({ id, version, signal, fetchImpl } = {}) {
  const idText = typeof id === 'number' ? String(id) : typeof id === 'string' ? id.trim() : ''
  if (!idText) throw new AdminApiError('缺少提案 ID，无法签发短期凭据。', { kind: 'validation' })
  if (!Number.isSafeInteger(version) || version < 1) {
    throw new AdminApiError('缺少待发布任务版本号，请刷新后重试。', { kind: 'validation' })
  }
  const data = await requestJson(
    `${OWNER_ADMIN_PATHS.publish}/credential`,
    {
      method: 'POST',
      headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
      credentials: 'same-origin',
      cache: 'no-store',
      body: JSON.stringify({ id, version }),
      signal
    },
    fetchImpl
  )
  const raw = data.credential
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    throw new AdminApiError('管理后台返回的短期凭据格式不正确，请重试。', { status: 200, kind: 'invalid' })
  }
  if (
    raw.schema !== 'ctamap.admin-publish-credential.v1' ||
    typeof raw.token !== 'string' ||
    !CREDENTIAL_TOKEN_RE.test(raw.token) ||
    raw.scheme !== 'Bearer' ||
    typeof raw.job_id !== 'string' || !raw.job_id ||
    typeof raw.version !== 'number' || raw.version !== version ||
    typeof raw.expires_at !== 'string' || !raw.expires_at
  ) {
    throw new AdminApiError('管理后台返回的短期凭据内容不完整，请重试。', { status: 200, kind: 'invalid' })
  }
  return {
    token: raw.token,
    credentialId: typeof raw.credential_id === 'string' ? raw.credential_id : '',
    jobId: raw.job_id,
    version: raw.version,
    expiresAt: raw.expires_at,
    ttlSeconds: Number.isSafeInteger(raw.ttl_seconds) ? raw.ttl_seconds : null
  }
}

export function isOwnerGate(error) {
  return error instanceof AdminApiError && (error.kind === 'owner' || error.kind === 'login' || error.kind === 'credential')
}

export const ADMIN_PUBLISH_CONTRACT = Object.freeze({
  ownerPaths: OWNER_ADMIN_PATHS,
  decisions: Object.freeze(['approve', 'reject'])
})
