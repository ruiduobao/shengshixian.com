/*
 * 已采纳修订历史（/api/reviews?status=accepted&history=1）的“依据”安全链接化。
 *
 * 输出与 eventProvenance.js 的 source 结构保持同构：
 *   { segments, linkCount, blockedCount, officialHttpCount, redacted }
 * segments 仅含 text / link / blocked 三类；blocked 与 text 均不含 href。
 *
 * 公开字段契约（web-next/cloud/proposals.mjs 与 web-next/server/review.py）：
 *   - 仅 history=1 的公开响应包含 source；匿名 accepted 普通列表不包含 source。
 *   - history source 只可能是 null、规范公文编号，或 https 的 *.gov.cn 链接
 *     （无用户名/口令、端口、query、hash、百分号编码）。
 *   - 其他值即使被直接注入，也在客户端整段隐藏为 blocked，不回显原文、不产生 href。
 *   - 本模块不放宽既有 EventProvenance 白名单；民政部原站 HTTP 等由 history 接口
 *     置 null 的来源不在此链接化，页面必须明示“未注明公开依据”。
 */
export const REVISION_SOURCE_MAX = 200
export const REVISION_SOURCE_MISSING_NOTE = '未注明公开依据'
export const REVISION_SOURCE_BLOCK_TEXT = '[出处未公开]'
export const REVISION_SOURCE_REJECT_REASON = 'not-public-source'

const HISTORY_DOC_RE = /^[\p{Script=Han}]{1,12}(?:发|函|令|公告)〔\d{4}〕\d{1,6}号$/u
const HISTORY_GOV_URL_RE = /^https:\/\/[a-z0-9.-]+\.gov\.cn(?:\/[A-Za-z0-9._/-]*)?$/i
const REJECT_REASON_LABELS = Object.freeze({
  [REVISION_SOURCE_REJECT_REASON]: '非公开或非规范来源，未启用链接'
})

export function revisionSourceBlockLabel(reason) {
  return REJECT_REASON_LABELS[reason] || '链接未启用'
}

function emptySource() {
  return {
    segments: [],
    linkCount: 0,
    blockedCount: 0,
    officialHttpCount: 0,
    redacted: false
  }
}

function blockedSource() {
  return {
    segments: [{
      type: 'blocked',
      text: REVISION_SOURCE_BLOCK_TEXT,
      reason: REVISION_SOURCE_REJECT_REASON
    }],
    linkCount: 0,
    blockedCount: 1,
    officialHttpCount: 0,
    redacted: true
  }
}

function canonicalSource(text) {
  if (HISTORY_DOC_RE.test(text)) {
    return { type: 'text', text }
  }
  if (!HISTORY_GOV_URL_RE.test(text)) return null
  let url
  try {
    url = new URL(text)
  } catch {
    return null
  }
  if (url.protocol !== 'https:' || url.username || url.password || url.port || url.search || url.hash) {
    return null
  }
  const hostname = url.hostname.toLowerCase()
  if (!hostname.endsWith('.gov.cn') || hostname === '.gov.cn'
    || hostname.startsWith('.') || hostname.includes('..') || hostname.endsWith('.')) {
    return null
  }
  const href = url.href
  if (!HISTORY_GOV_URL_RE.test(href)) return null
  return {
    type: 'link',
    text: href,
    href,
    hostname,
    scheme: 'https',
    officialHttp: false
  }
}

/**
 * 解析一条公开修订历史记录的 source 字段。
 * 缺失（null/undefined/空串）返回空 segments；任何不合公开契约的值只返回
 * 通用 blocked 片段，绝不保留原始路径、凭据或非公开文本。
 */
export function parseRevisionSource(value) {
  if (value == null) return emptySource()
  if (typeof value !== 'string') return blockedSource()
  const text = value.trim()
  if (!text) return emptySource()
  if (text.length > REVISION_SOURCE_MAX) return blockedSource()
  const segment = canonicalSource(text)
  if (!segment) return blockedSource()
  const isLink = segment.type === 'link'
  return {
    segments: [segment],
    linkCount: isLink ? 1 : 0,
    blockedCount: 0,
    officialHttpCount: 0,
    redacted: false
  }
}

/**
 * 只读取公开历史记录的 source，不读取或透传 reason/reviewReason/owner 等字段。
 * 仅 view === 'history' 时才信任 source；匿名 accepted 普通列表视图一律视为无公开依据。
 */
export function summarizeRevisionProvenance(raw, options = {}) {
  const view = options.view === undefined ? 'history' : options.view
  const eligible = view === 'history'
    && raw && typeof raw === 'object' && !Array.isArray(raw)
  const source = eligible ? parseRevisionSource(raw.source) : emptySource()
  const hasSource = source.segments.length > 0
  return {
    source,
    hasSource,
    hasLink: source.linkCount > 0,
    redacted: source.redacted,
    missingNote: hasSource ? '' : REVISION_SOURCE_MISSING_NOTE
  }
}
