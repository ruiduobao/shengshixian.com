/*
 * 公开事件出处的展示/安全白名单（Changes 事件与年度差异详情共用）。
 *
 * 输入只来自已公开的 /changes/index.json 与 /changes/diffs/YYYY.json：
 *   - 出处文本拆为纯文本 / 可点击引用 / 未启用链接；
 *   - HTTPS 仅允许公网主机名、无凭据、无显式端口；
 *   - 民政部原站 HTTP 仅允许 xzqh.mca.gov.cn 的规范入口：
 *       /description?dcpid=YYYY 或 /statistics/YYYY.html
 *     保持原 HTTP 可点击并标明“原站 HTTP”，不静默改写为 HTTPS；
 *   - 其他协议/内网/凭据/伪装端口/非规范路径均不出 href；
 *   - 内部路径与凭据样式文本整段隐藏（不保留参数值或路径尾部）。
 */
export const EVENT_YEAR_MIN = 1949
export const EVENT_YEAR_MAX = 2026
export const EVENT_YEAR_BASIS_NOTE = '年份按年初快照显示，批复日期请查原文。'

const EVENT_ID_RE = /^[A-Za-z0-9_.:-]{1,120}$/
const YEAR_RE = /^\d{4}$/
const MAX_SOURCE_TEXT = 2000
const MAX_TITLE_TEXT = 240
const OFFICIAL_MCA_HTTP_RE = /^http:\/\/xzqh\.mca\.gov\.cn\/(?:description\?dcpid=\d{4}|statistics\/\d{4}\.html)$/
const URL_TOKEN_RE = /[A-Za-z][A-Za-z0-9+.-]*:\/\/[^\s，。；、）】"'<>]+|www\.[^\s，。；、）】"'<>]+/gi
const SENSITIVE_QUERY_RE = /[?&#](?:api[_-]?key|access[_-]?token|token|secret|password|passwd|auth|signature|sig)=/i
const IPV4_RE = /^\d{1,3}(?:\.\d{1,3}){3}$/
const BLOCKED_HOST_SUFFIXES = Object.freeze([
  '.localhost', '.local', '.internal', '.lan', '.home.arpa', '.test', '.invalid', '.example'
])
const TOKEN_END = String.raw`[^\s，。；、,）】"'<>;]`
const PATH_END = String.raw`[^\n，。；、,）】"'<>;]`
// 整段隐藏：凭据键值、Bearer、常见密钥、内部绝对/相对路径、邮箱。
const UNSAFE_TEXT_RE = new RegExp([
  String.raw`["'][^"'\r\n]*(?:[A-Za-z]:[\\/]|\/(?:home|Users|root|mnt|private|var\/folders)\/|(?:research|runtime|docs\/releases)\/)[^"'\r\n]*["']`,
  String.raw`(?<![A-Za-z0-9])[A-Za-z]:[\\/]${PATH_END}*`,
  String.raw`\\\\${PATH_END}+`,
  String.raw`(?<![A-Za-z0-9])/(?:home|Users|root|mnt|private|var\/folders)(?:\/${PATH_END}*)?`,
  String.raw`(?<![A-Za-z0-9])(?:research|runtime|docs\/releases)(?:\/${PATH_END}*)?`,
  String.raw`(?<![A-Za-z0-9])\.\.?[\\/]${PATH_END}*`,
  String.raw`file:\/\/${PATH_END}*`,
  String.raw`(?<![A-Za-z0-9])(?:authorization|auth|api[_-]?key|access[_-]?token|token|secret|password|passwd|pwd)\b\s*[:=]\s*["'][^"'\r\n]*["']`,
  String.raw`(?<![A-Za-z0-9])(?:authorization|auth)\b\s*[:=]\s*(?:Bearer\s+)?["']?${TOKEN_END}+`,
  String.raw`(?<![A-Za-z0-9])(?:api[_-]?key|access[_-]?token|token|secret|password|passwd|pwd)\b\s*[:=]\s*["']?${TOKEN_END}+`,
  String.raw`\bBearer\s+[A-Za-z0-9._-]+`,
  String.raw`(?<![A-Za-z0-9])sk-[A-Za-z0-9]{8,}`,
  String.raw`[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}`
].join('|'), 'gi')
const BLOCK_REASON_LABELS = Object.freeze({
  'non-canonical-http': '非规范 HTTP 链接，未启用点击',
  'unsupported-scheme': '链接未启用',
  'missing-scheme': '缺少协议，未启用点击',
  'invalid-url': '链接格式无效',
  'sensitive-url': '链接已隐藏',
  'explicit-port': '链接未启用',
  'private-host': '链接已隐藏'
})

export function sourceBlockLabel(reason) {
  return BLOCK_REASON_LABELS[reason] || '链接未启用'
}

function asText(value) {
  if (typeof value === 'string') return value
  if (typeof value === 'number' && Number.isFinite(value)) return String(value)
  if (typeof value === 'boolean') return value ? 'true' : 'false'
  return ''
}

function stripControls(text) {
  return text
    .replace(/\r\n?/g, ' ')
    .replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F-\u009F]/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
}

function scrubText(value, max) {
  const source = stripControls(asText(value))
  const replaced = source.replace(UNSAFE_TEXT_RE, '[已隐藏]')
  let text = replaced
  const redacted = replaced !== source
  if (text.length > max) text = `${text.slice(0, max)}…`
  return { text, redacted }
}

function trimTrailingPunctuation(token) {
  let core = token
  let trailing = ''
  const pairs = [['(', ')'], ['[', ']'], ['{', '}']]
  while (core.length > 1) {
    const last = core[core.length - 1]
    if ('.,;:!?'.includes(last)) {
      trailing = last + trailing
      core = core.slice(0, -1)
      continue
    }
    const pair = pairs.find(([, close]) => close === last)
    if (!pair) break
    const opens = core.split(pair[0]).length - 1
    const closes = core.split(pair[1]).length - 1
    if (closes <= opens) break
    trailing = last + trailing
    core = core.slice(0, -1)
  }
  return { token: core, trailing }
}

function isPublicHostname(hostname) {
  const host = String(hostname || '').toLowerCase()
  if (!host || host.length > 253) return false
  if (host === 'localhost' || host.endsWith('.')) return false
  if (BLOCKED_HOST_SUFFIXES.some((suffix) => host.endsWith(suffix))) return false
  if (host.startsWith('[') || host.includes(':')) return false
  if (IPV4_RE.test(host)) return false
  if (!host.includes('.') || host.startsWith('.') || host.includes('..')) return false
  if (!/^[a-z0-9.-]+$/.test(host)) return false
  return true
}

function blocked(reason, text) {
  return { type: 'blocked', text, reason }
}

function containsSensitiveUrlText(token) {
  if (SENSITIVE_QUERY_RE.test(token)) return true
  return /(?:^|:\/\/)[^/?#]*@/.test(token)
}

function classifyUrl(token) {
  if (token.toLowerCase().startsWith('www.')) {
    const text = containsSensitiveUrlText(token) ? '[含凭据的链接已隐藏]' : token
    return blocked('missing-scheme', text)
  }
  const authorityMatch = /^[A-Za-z][A-Za-z0-9+.-]*:\/\/([^/?#]*)/.exec(token)
  const authority = authorityMatch ? authorityMatch[1] : ''
  if (authority.includes('@')) return blocked('sensitive-url', '[含凭据的链接已隐藏]')
  if (/:\d+$/.test(authority) || (authority.startsWith('[') && authority.includes(']:'))) {
    return blocked('explicit-port', '[链接未启用]')
  }

  let url
  try {
    url = new URL(token)
  } catch {
    const text = containsSensitiveUrlText(token) ? '[含凭据的链接已隐藏]' : token
    return blocked('invalid-url', text)
  }
  if (url.protocol === 'file:') return blocked('unsupported-scheme', '[本地文件链接已隐藏]')
  if (url.username || url.password) return blocked('sensitive-url', '[含凭据的链接已隐藏]')
  if (SENSITIVE_QUERY_RE.test(`${url.search}${url.hash}`)) return blocked('sensitive-url', '[含凭据的链接已隐藏]')

  if (OFFICIAL_MCA_HTTP_RE.test(token)) {
    if (url.protocol !== 'http:' || url.hostname !== 'xzqh.mca.gov.cn' || url.port
      || url.username || url.password || url.hash) {
      return blocked('non-canonical-http', '[链接未启用]')
    }
    return {
      type: 'link',
      text: token,
      href: token,
      hostname: 'xzqh.mca.gov.cn',
      scheme: 'http',
      officialHttp: true
    }
  }
  if (url.protocol !== 'https:') {
    if (url.protocol === 'http:') {
      if (!isPublicHostname(url.hostname)) return blocked('private-host', '[链接已隐藏]')
      return blocked('non-canonical-http', token)
    }
    return blocked('unsupported-scheme', '[不支持的链接已隐藏]')
  }
  if (url.port) return blocked('explicit-port', '[链接未启用]')
  if (!isPublicHostname(url.hostname)) return blocked('private-host', '[链接已隐藏]')
  return {
    type: 'link',
    text: token,
    href: url.href,
    hostname: url.hostname.toLowerCase(),
    scheme: 'https',
    officialHttp: false
  }
}

/**
 * 把出处文本拆成可安全展示的片段。
 * @returns {{segments: Array<object>, linkCount: number, blockedCount: number, officialHttpCount: number, redacted: boolean}}
 */
export function parseSourceSegments(source, options = {}) {
  const maxLen = Number.isFinite(options.maxLen) ? Math.max(1, options.maxLen) : MAX_SOURCE_TEXT
  const raw = asText(source)
  if (!raw.trim()) {
    return { segments: [], linkCount: 0, blockedCount: 0, officialHttpCount: 0, redacted: false }
  }
  let text = stripControls(raw)
  if (text.length > maxLen) text = `${text.slice(0, maxLen)}…`
  const segments = []
  let redacted = false
  let linkCount = 0
  let blockedCount = 0
  let officialHttpCount = 0

  const pushText = (value) => {
    const result = scrubText(value, maxLen)
    if (result.redacted) redacted = true
    if (!result.text) return
    const last = segments[segments.length - 1]
    if (last && last.type === 'text') last.text += result.text
    else segments.push({ type: 'text', text: result.text })
  }

  URL_TOKEN_RE.lastIndex = 0
  let lastIndex = 0
  let match
  while ((match = URL_TOKEN_RE.exec(text))) {
    const start = match.index
    const end = start + match[0].length
    if (start > lastIndex) pushText(text.slice(lastIndex, start))
    const { token, trailing } = trimTrailingPunctuation(match[0])
    if (token) {
      const segment = classifyUrl(token)
      if (segment.type === 'link') {
        linkCount += 1
        if (segment.officialHttp) officialHttpCount += 1
      } else {
        blockedCount += 1
      }
      segments.push(segment)
    }
    if (trailing) pushText(trailing)
    lastIndex = end
  }
  if (lastIndex < text.length) pushText(text.slice(lastIndex))

  return { segments, linkCount, blockedCount, officialHttpCount, redacted }
}

function validYear(value) {
  const text = asText(value).trim()
  if (!YEAR_RE.test(text)) return ''
  const year = Number(text)
  return Number.isInteger(year) && year >= EVENT_YEAR_MIN && year <= EVENT_YEAR_MAX ? text : ''
}

export function buildEventPermalink(event, options = {}) {
  if (!event || typeof event !== 'object' || Array.isArray(event)) return null
  const id = asText(event.id).trim()
  const year = validYear(event.year)
  if (!EVENT_ID_RE.test(id) || !year) return null
  const view = options.view === 'diffs' ? 'diffs' : 'history'
  return `/changes/?${new URLSearchParams({ view, year, id })}`
}

export function summarizeEventProvenance(raw, options = {}) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    return {
      id: '',
      year: '',
      title: '',
      source: { segments: [], linkCount: 0, blockedCount: 0, officialHttpCount: 0, redacted: false },
      hasSource: false,
      permalink: null,
      redacted: false
    }
  }
  const idScrub = scrubText(raw.id, 120)
  const id = EVENT_ID_RE.test(idScrub.text) ? idScrub.text : ''
  const year = validYear(raw.year)
  const titleScrub = scrubText(raw.title, MAX_TITLE_TEXT)
  const source = parseSourceSegments(raw.source, { maxLen: MAX_SOURCE_TEXT })
  return {
    id,
    year,
    title: titleScrub.text,
    source,
    hasSource: source.segments.length > 0,
    permalink: buildEventPermalink({ id, year }, { view: options.view }),
    redacted: Boolean(idScrub.redacted || titleScrub.redacted || source.redacted)
  }
}
