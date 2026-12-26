/*
 * Shared unit-count / category summary logic for public pages.
 * Precomputed lightweight data comes from existing yearly kind attributes and
 * the public native year index (totals only); no geometry is read at runtime.
 * Rules: level + kind + exact carrier code, never name-suffix guessing.
 */
import defaultUnitCategorySummary from '../data/unit-category-summary.js'
import { isDisplayOnlyPrefecture } from './displayCarriers.js'

export const UNIT_LEVELS = Object.freeze(['province', 'prefecture', 'county'])
export const UNIT_LEVEL_LABELS = Object.freeze({ province: '省级', prefecture: '地级', county: '县级' })
export const SPECIAL_SURFACE_LABEL = '特殊面'
export const UNCLASSIFIED_LABEL = '未分类'

const SCOPE_RE = /^\d{6}$/
const YEAR_MIN = 1949
const YEAR_MAX = 2026

const KNOWN_CATEGORY = {
  province: new Set(['省', '自治区', '直辖市', '特别行政区', '行政公署区', '未回归过渡地区']),
  prefecture: new Set(['地级市', '地区', '自治州', '盟', '不设区地级市', '行政区', '省辖县级市']),
  county: new Set(['县', '市辖区', '县级市', '自治县', '旗', '自治旗', '特区', '林区', '区', '矿区', '工农区', '镇']),
}
const PROVINCE_INTERNAL_KINDS = new Set(['R2载体', '不统计', '覆盖载体', '制图占位'])
const SPECIAL_PREFECTURE_KINDS = new Set([
  '不统计', '市辖区', '县', '省直辖县级行政区划', '自治区直辖县级行政区划',
  '覆盖载体', 'R2载体', '制图占位', '非行政聚合', '管理区（非建制）', '未回归过渡地区'
])
const SPECIAL_COUNTY_KINDS = new Set([
  '不统计', '管理区（非建制）', '办事处', '非行政聚合', '覆盖载体', 'R2载体',
  '制图占位', '未回归过渡地区', '地级市(直管)'
])
const COUNTY_HISTORICAL_KINDS = new Set(['区', '矿区', '工农区', '镇'])

export function normalizeUnitLevel(value) {
  const text = value == null ? '' : String(value).trim().toLowerCase()
  if (!text || text === 'all' || text === 'whole' || text === 'year') return 'all'
  if (text === 'maritime' || text === 'line' || text === 'ten-segment-line') return 'maritime'
  return UNIT_LEVELS.includes(text) ? text : 'invalid'
}

export function normalizeUnitScope(value) {
  const text = value == null ? '' : String(value).trim()
  if (!text || text === 'all') return 'all'
  return SCOPE_RE.test(text) ? text : 'invalid'
}

function normalizeYear(year) {
  const text = year == null ? '' : String(year).trim()
  if (!/^\d{4}$/.test(text)) return null
  const number = Number(text)
  return Number.isInteger(number) && number >= YEAR_MIN && number <= YEAR_MAX ? number : null
}

function normalizeBucket(raw, level, data) {
  if (!raw || typeof raw !== 'object') return null
  const { normalCount, specialCount, total, categories } = raw
  if (![normalCount, specialCount, total].every((v) => Number.isSafeInteger(v) && v >= 0)) return null
  if (normalCount + specialCount !== total) return null
  if (!categories || typeof categories !== 'object' || Array.isArray(categories)) return null
  const order = Array.isArray(data?.levels?.[level]?.order) ? data.levels[level].order : []
  const keys = [
    ...order.filter((label) => Object.prototype.hasOwnProperty.call(categories, label)),
    ...Object.keys(categories).filter((label) => !order.includes(label)).sort()
  ]
  const rows = []
  let sum = 0
  for (const label of keys) {
    const count = categories[label]
    if (!Number.isSafeInteger(count) || count < 0) return null
    if (count > 0) {
      rows.push({ label, count })
      sum += count
    }
  }
  if (sum !== normalCount) return null
  return { normalCount, specialCount, total, categories: rows }
}

function levelBucket(data, yearData, level, scope) {
  const levelData = yearData?.[level]
  if (!levelData) return null
  const raw = scope === 'all' ? levelData.all : levelData.scopes?.[scope]
  return normalizeBucket(raw, level, data)
}

/**
 * Resolve unit summary for a year + level + scope.
 * level: province|prefecture|county|all|maritime; scope: all|six-digit province code.
 */
export function getUnitSummary({ year, level = 'all', scope = 'all', data = defaultUnitCategorySummary } = {}) {
  const y = normalizeYear(year)
  if (y == null) return { ok: false, reason: 'invalid-year', message: '年份参数无效' }
  const lv = normalizeUnitLevel(level)
  if (lv === 'invalid') return { ok: false, reason: 'invalid-level', message: '层级参数无效' }
  const sc = normalizeUnitScope(scope)
  if (sc === 'invalid') return { ok: false, reason: 'invalid-scope', message: '范围参数无效' }
  if (lv === 'maritime') {
    const segments = Number.isSafeInteger(data?.maritime?.segments) && data.maritime.segments >= 0
      ? data.maritime.segments : 10
    return {
      ok: true, kind: 'maritime', year: y, level: 'maritime', scope: sc,
      label: String(data?.maritime?.label || '十段线'), segments,
      normalCount: 0, specialCount: 0, total: 0, categories: [],
      note: String(data?.maritime?.note || '现代参考共享线，单列段数，不计入行政单位。')
    }
  }
  const yearData = data?.years?.[String(y)]
  if (!yearData) return { ok: false, reason: 'unavailable-year', message: '该年份暂无统计数据' }

  if (lv === 'all') {
    const levels = []
    for (const itemLevel of UNIT_LEVELS) {
      const bucket = levelBucket(data, yearData, itemLevel, sc)
      if (!bucket) return { ok: false, reason: 'missing-scope', message: '该年份或范围暂无完整统计数据' }
      levels.push({
        level: itemLevel,
        label: UNIT_LEVEL_LABELS[itemLevel],
        normalCount: bucket.normalCount,
        specialCount: bucket.specialCount,
        total: bucket.total,
        categories: bucket.categories
      })
    }
    return {
      ok: true, kind: 'whole', year: y, level: 'all', scope: sc,
      levels,
      normalCount: levels.reduce((sum, item) => sum + item.normalCount, 0),
      specialCount: levels.reduce((sum, item) => sum + item.specialCount, 0),
      total: levels.reduce((sum, item) => sum + item.total, 0),
      categories: []
    }
  }

  const bucket = levelBucket(data, yearData, lv, sc)
  if (!bucket) return { ok: false, reason: 'missing-scope', message: '该年份或范围暂无统计数据' }
  return {
    ok: true, kind: 'level', year: y, level: lv, scope: sc,
    label: UNIT_LEVEL_LABELS[lv],
    normalCount: bucket.normalCount,
    specialCount: bucket.specialCount,
    total: bucket.total,
    categories: bucket.categories
  }
}

/** View-state resolver: loading/error always clears stale numbers and never shows partial counts. */
export function resolveUnitSummaryView({ year, level = 'all', scope = 'all', loading = false, error = '', data = defaultUnitCategorySummary } = {}) {
  if (loading) return { state: 'loading', summary: null, message: '统计读取中…' }
  if (error) return { state: 'error', summary: null, message: '统计暂不可用，请稍后重试。' }
  const summary = getUnitSummary({ year, level, scope, data })
  if (!summary.ok) {
    const message = summary.reason === 'invalid-year' || summary.reason === 'invalid-level' || summary.reason === 'invalid-scope'
      ? '统计参数无效，暂不可用。'
      : '该年份或范围暂无完整统计数据。'
    return { state: 'unavailable', summary: null, message }
  }
  return { state: 'ready', summary, message: '' }
}

export function unitSummaryKey({ year, level = 'all', scope = 'all' } = {}) {
  return `${year == null ? '' : String(year).trim()}|${normalizeUnitLevel(level)}|${normalizeUnitScope(scope)}`
}

// <home-summary-split>
// Feature classification below is not part of the homepage summary subset and
// depends on ./displayCarriers.js; the generator cuts here so the homepage bundle
// never carries display-only registries or unused classifier code.
function featureText(value) { return value == null ? '' : String(value).trim() }

/** Pure feature classifier mirror (same level+kind+exact carrier rules; no name suffix). */
export function classifyUnitFeature(feature, fallbackLevel = '') {
  const props = feature && typeof feature === 'object' && feature.properties && typeof feature.properties === 'object'
    ? feature.properties : (feature || {})
  const level = normalizeUnitLevel(fallbackLevel || props.level)
  const kind = featureText(props.kind)
  const code = featureText(props.code)
  const provinceCode = featureText(props.provinceCode)
  const six = SCOPE_RE.test(code)
  if (level === 'province') {
    if (!six || code === '000000') return { special: true, category: null, kind, reason: 'carrier-code' }
    if (PROVINCE_INTERNAL_KINDS.has(kind)) return { special: false, category: UNCLASSIFIED_LABEL, kind, reason: 'province-internal-kind' }
    if (KNOWN_CATEGORY.province.has(kind)) return { special: false, category: kind, kind, reason: 'kind' }
    return { special: false, category: UNCLASSIFIED_LABEL, kind, reason: 'unclassified' }
  }
  if (level === 'prefecture') {
    if (!six || code === '000000') return { special: true, category: null, kind, reason: 'carrier-code' }
    // Display-only carriers have blank/opaque kind but are already counted as special
    // in the precomputed aggregates; match by native featureId + year, never by code.
    if (isDisplayOnlyPrefecture(feature)) return { special: true, category: null, kind, reason: 'display-only-prefecture' }
    if (SPECIAL_PREFECTURE_KINDS.has(kind)) return { special: true, category: null, kind, reason: 'prefecture-container-or-nonstat' }
    if (KNOWN_CATEGORY.prefecture.has(kind)) return { special: false, category: kind, kind, reason: 'kind' }
    return { special: false, category: UNCLASSIFIED_LABEL, kind, reason: 'unclassified' }
  }
  if (level === 'county') {
    if (!six || code === '000000') return { special: true, category: null, kind, reason: 'carrier-code' }
    if (SPECIAL_COUNTY_KINDS.has(kind)) return { special: true, category: null, kind, reason: 'county-nonadmin' }
    if (KNOWN_CATEGORY.county.has(kind)) return { special: false, category: kind, kind, reason: 'kind' }
    if (COUNTY_HISTORICAL_KINDS.has(kind)) return { special: false, category: kind, kind, reason: 'historical-kind' }
    return { special: false, category: UNCLASSIFIED_LABEL, kind, reason: 'unclassified' }
  }
  return { special: true, category: null, kind, reason: 'unknown-level' }
}

/** Summarize an already-loaded feature list (same order/keys as component contract). */
export function summarizeUnitFeatures(features, { level = 'all', year = null, data = defaultUnitCategorySummary } = {}) {
  const list = Array.isArray(features) ? features.filter((item) => item && typeof item === 'object') : []
  const y = year == null || String(year).trim() === '' ? null : normalizeYear(year)
  const filtered = y == null ? list : list.filter((feature) => {
    const props = feature.properties && typeof feature.properties === 'object' ? feature.properties : feature
    return props.year == null || String(props.year).trim() === '' || Number(props.year) === y
  })
  const targetLevel = normalizeUnitLevel(level)
  const levels = targetLevel === 'all' ? UNIT_LEVELS : [targetLevel]
  const summarizeLevel = (lv) => {
    const items = filtered.filter((feature) => {
      const props = feature.properties && typeof feature.properties === 'object' ? feature.properties : feature
      return normalizeUnitLevel(props.level) === lv
    })
    const counts = new Map()
    let specialCount = 0
    for (const feature of items) {
      const result = classifyUnitFeature(feature, lv)
      if (result.special) { specialCount += 1; continue }
      counts.set(result.category, (counts.get(result.category) || 0) + 1)
    }
    const order = Array.isArray(data?.levels?.[lv]?.order) ? data.levels[lv].order : []
    const labels = [...order.filter((label) => counts.has(label)), ...[...counts.keys()].filter((label) => !order.includes(label)).sort()]
    const categories = labels.map((label) => ({ label, count: counts.get(label) }))
    const normalCount = categories.reduce((sum, item) => sum + item.count, 0)
    return { level: lv, label: UNIT_LEVEL_LABELS[lv], normalCount, specialCount, total: normalCount + specialCount, categories }
  }
  if (levels.length === 1) return summarizeLevel(levels[0])
  const rows = levels.map(summarizeLevel)
  return {
    level: 'all',
    levels: rows,
    normalCount: rows.reduce((sum, item) => sum + item.normalCount, 0),
    specialCount: rows.reduce((sum, item) => sum + item.specialCount, 0),
    total: rows.reduce((sum, item) => sum + item.total, 0),
    categories: []
  }
}
