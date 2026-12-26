/*
 * Public feature-property display contract shared by Atlas, Compare and Home.
 *
 * The feature APIs expose exactly these eight public properties. UI code must
 * render all of them (for province, prefecture and county features) and must
 * ignore every other field, so internal/derived data can never be guessed or
 * surfaced through a map click panel.
 */
export const PUBLIC_FEATURE_FIELDS = Object.freeze([
  'featureId',
  'code',
  'name',
  'level',
  'provinceCode',
  'provinceName',
  'year',
  'kind'
])

export const PUBLIC_FEATURE_LABELS = Object.freeze({
  featureId: '要素标识',
  code: '代码',
  name: '名称',
  level: '层级',
  provinceCode: '省级代码',
  provinceName: '所属省级',
  year: '年份',
  kind: '类别'
})

const PUBLIC_FIELD_SET = new Set(PUBLIC_FEATURE_FIELDS)

export function isPublicFeatureField(field) {
  return typeof field === 'string' && PUBLIC_FIELD_SET.has(field)
}

function publicScalar(value) {
  if (value == null) return null
  if (typeof value === 'string' || typeof value === 'boolean') return value
  if (typeof value === 'number') return Number.isFinite(value) ? value : null
  return null
}

function ownPublicValue(properties, field) {
  if (!properties || typeof properties !== 'object' || Array.isArray(properties)) {
    return { present: false, value: null }
  }
  const descriptor = Object.getOwnPropertyDescriptor(properties, field)
  if (!descriptor || !Object.prototype.hasOwnProperty.call(descriptor, 'value')) {
    return { present: false, value: null }
  }
  return { present: true, value: publicScalar(descriptor.value) }
}

/** Return only the public whitelist fields that the API response actually owns. */
export function pickPublicProperties(properties) {
  const picked = {}
  for (const field of PUBLIC_FEATURE_FIELDS) {
    const entry = ownPublicValue(properties, field)
    if (entry.present) picked[field] = entry.value
  }
  return picked
}

export function formatPublicValue(value) {
  const scalar = publicScalar(value)
  if (scalar == null) return '—'
  if (typeof scalar === 'string') return scalar.trim() ? scalar : '—'
  return String(scalar)
}

/**
 * Build display rows in the canonical public-field order.
 * Missing fields are not fabricated; unknown/internal keys are never read.
 */
export function publicPropertyRows(properties) {
  const rows = []
  for (const field of PUBLIC_FEATURE_FIELDS) {
    const entry = ownPublicValue(properties, field)
    if (!entry.present) continue
    rows.push({
      key: field,
      field,
      label: PUBLIC_FEATURE_LABELS[field],
      value: formatPublicValue(entry.value)
    })
  }
  return rows
}
