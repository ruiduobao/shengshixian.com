/*
 * Public API error contract for the browser.
 *
 * Mirrors cloud/public-errors.mjs: every public API failure maps to one of a
 * small stable set of codes with one fixed Chinese message. Raw server text is
 * never shown verbatim; internal root pins, environment variable names, SQL
 * text and review watermarks are stripped as defense in depth.
 */

export const PUBLIC_ERRORS = Object.freeze({
  invalid_request: { message: '请求参数无效，请检查输入后重试。', retryable: false },
  unauthenticated: { message: '当前操作需要管理员或审核权限。', retryable: false },
  forbidden: { message: '无权读取该数据。', retryable: false },
  not_found: { message: '未找到对应接口或数据，请检查年份、层级或地址后重试。', retryable: false },
  not_built: { message: '相关数据尚未构建，请稍后重试。', retryable: true },
  method_not_allowed: { message: '不支持当前请求方法，请按接口说明重试。', retryable: false },
  conflict: { message: '数据状态已变化，请刷新后重试。', retryable: true },
  partial_coverage_nationwide_unavailable: {
    message: '局部覆盖（全国不可用）：当前数据仅覆盖有限范围，请选择具体省份后重试。',
    retryable: false,
  },
  too_large: { message: '请求数据范围过大，请缩小范围后重试。', retryable: false },
  uri_too_long: { message: '请求地址过长。', retryable: false },
  unsupported_media_type: { message: '不支持当前请求的数据格式，请检查后重试。', retryable: false },
  range_not_satisfiable: { message: '请求的文件范围无效，请重试。', retryable: false },
  rate_limited: { message: '操作过于频繁，请稍后再试。', retryable: true },
  unavailable: { message: '服务暂时不可用，请稍后重试。', retryable: true },
  corrupt: { message: '数据校验暂时失败，请稍后重试。', retryable: true },
  history_index_unavailable: { message: '全历史搜索索引暂不可用，请稍后重试。', retryable: true },
})

const CODE_ALIASES = Object.freeze({
  invalid_request: 'invalid_request',
  not_found: 'not_found',
  not_built: 'not_built',
  method_not_allowed: 'method_not_allowed',
  too_large: 'too_large',
  range_not_satisfiable: 'range_not_satisfiable',
  conflict: 'conflict',
  review_conflict: 'conflict',
  stale_base_version: 'conflict',
  partial_coverage_nationwide_unavailable: 'partial_coverage_nationwide_unavailable',
  forbidden: 'forbidden',
  unauthenticated: 'unauthenticated',
  unauthorized: 'unauthenticated',
  unavailable: 'unavailable',
  corrupt: 'corrupt',
  incomplete: 'corrupt',
  history_index_unavailable: 'history_index_unavailable',
  phase_root_unconfigured: 'unavailable',
  phase_root_missing: 'unavailable',
  phase_root_corrupt: 'corrupt',
  overlay_manifest_missing: 'corrupt',
  full_scope_registry_missing: 'corrupt',
  full_scope_registry_unapproved: 'corrupt',
  full_scope_registry_invalid: 'corrupt',
  incomplete_full_coverage: 'corrupt',
  year_scope_registry_mismatch: 'corrupt',
  annual_binding_invalid: 'unavailable',
  annual_binding_required: 'unavailable',
  index_pin_required: 'unavailable',
  index_pin_invalid: 'unavailable',
  index_key_invalid: 'unavailable',
  index_missing: 'unavailable',
  index_pin_mismatch: 'corrupt',
})

const ENV_NAME_RE = /\b(?:NATIVE_FEATURES|NATIVE_ANNUAL|ANNUAL_DOWNLOADS|HISTORY|TENCENT_SES|AUTH_EMAIL|OWNER_ADMIN|MAP_CATALOG|AUTH_ORIGIN|PUBLIC_ORIGIN|ADMIN_PUBLISH|REVIEW|CLOUDFLARE|CF)[A-Z0-9_]*\b/g
const HEX_DIGEST_RE = /\b[0-9a-fA-F]{32,128}\b/g
const SQL_TEXT_RE = /\b(?:SELECT|INSERT|UPDATE|DELETE|FROM|WHERE|JOIN|ORDER\s+BY|GROUP\s+BY|MAX\s*\([^)]*\)|CREATE\s+TABLE|PRAGMA)\b[\s\S]*/gi
const SQL_TABLE_RE = /\b(?:topology_review_events|topology_features|topology_proposals|topology_neighbors|reviewed_attribute_patches|reviewed_overlay_clock|map_catalog_state|map_published_layers|web_proposals|web_review_events|web_proposal_baselines|account_email_codes|admin_publish_[a-z_]+|owner_notification_[a-z_]+)\b/gi
const REVIEW_REVISION_RE = /\.?rev:\d+|d\d+\.r\d+|review[_ -]?watermark/gi

export function publicCodeForStatus(status) {
  const numeric = Number(status)
  if (numeric === 400 || numeric === 422) return 'invalid_request'
  if (numeric === 401) return 'unauthenticated'
  if (numeric === 403) return 'forbidden'
  if (numeric === 404) return 'not_found'
  if (numeric === 405) return 'method_not_allowed'
  if (numeric === 409) return 'conflict'
  if (numeric === 413) return 'too_large'
  if (numeric === 414) return 'uri_too_long'
  if (numeric === 415) return 'unsupported_media_type'
  if (numeric === 416) return 'range_not_satisfiable'
  if (numeric === 429) return 'rate_limited'
  if (numeric >= 500) return 'unavailable'
  return 'invalid_request'
}

export function publicCodeFor(code, status = 0) {
  if (typeof code === 'string' && Object.prototype.hasOwnProperty.call(CODE_ALIASES, code)) {
    return CODE_ALIASES[code]
  }
  if (typeof code === 'string' && Object.prototype.hasOwnProperty.call(PUBLIC_ERRORS, code)) {
    return code
  }
  return publicCodeForStatus(status)
}

export function publicErrorInfo(code, status = 0) {
  const resolved = publicCodeFor(code, status)
  const definition = PUBLIC_ERRORS[resolved] || PUBLIC_ERRORS.unavailable
  return { code: resolved, message: definition.message, retryable: definition.retryable }
}

/** Stable message for a public response code; keeps user retry guidance. */
export function publicErrorMessage(code, status = 0, fallback = '') {
  if (typeof code === 'string' && (Object.prototype.hasOwnProperty.call(CODE_ALIASES, code)
    || Object.prototype.hasOwnProperty.call(PUBLIC_ERRORS, code))) {
    return publicErrorInfo(code, status).message
  }
  if (Number(status) > 0) return publicErrorInfo('', status).message
  return fallback || PUBLIC_ERRORS.unavailable.message
}

/** Sanitize any message that may have come from an untrusted/external source. */
export function sanitizePublicMessage(text, fallback = '') {
  if (typeof text !== 'string') return fallback
  let cleaned = text
    .replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F]/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
  if (!cleaned) return fallback
  cleaned = cleaned
    .replace(ENV_NAME_RE, '[已隐藏]')
    .replace(HEX_DIGEST_RE, '[已隐藏]')
    .replace(SQL_TABLE_RE, '[已隐藏]')
    .replace(SQL_TEXT_RE, '[已隐藏]')
    .replace(REVIEW_REVISION_RE, '[已隐藏]')
    .trim()
  if (!cleaned) return fallback
  return cleaned.slice(0, 300)
}

/**
 * Extract a stable public error message from a parsed error body + status.
 * When the body has a known stable public code, use its fixed message even if
 * the server sent different text; otherwise fall back to status mapping.
 */
export function publicErrorFromPayload(body, status = 0, fallback = '') {
  const code = body && typeof body === 'object' && typeof body.code === 'string' ? body.code : ''
  if (typeof code === 'string' && (Object.prototype.hasOwnProperty.call(CODE_ALIASES, code)
    || Object.prototype.hasOwnProperty.call(PUBLIC_ERRORS, code))) {
    return publicErrorInfo(code, status)
  }
  if (Number(status) > 0) return publicErrorInfo('', status)
  return { code: '', message: sanitizePublicMessage(fallback, PUBLIC_ERRORS.unavailable.message), retryable: true }
}
