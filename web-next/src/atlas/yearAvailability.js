import { fetchYears } from './api.js'

// 年份可用性只认 /api/years 的真实返回，不在客户端伪造 1949–2026 可用范围。
// FULL_YEAR_OPTIONS 仅作年份域边界说明，不再作为任何空/失败回退选项。
const YEAR_MIN = 1949
const YEAR_MAX = 2026
export const FULL_YEAR_OPTIONS = Object.freeze(
  Array.from({ length: YEAR_MAX - YEAR_MIN + 1 }, (_, index) => YEAR_MAX - index)
)

// 路由变换/组件重挂期间保留“最近一次成功确认过的年份”，仅单年，不缓存整份 78 年范围。
const successfulYearByKey = new Map()

export function validYearValue(value) {
  if (value === null || value === undefined || value === '') return null
  const text = String(value).trim()
  if (!/^\d{4}$/.test(text)) return null
  const year = Number(text)
  return Number.isInteger(year) && year >= YEAR_MIN && year <= YEAR_MAX ? year : null
}

export function normalizeYearOptions(years) {
  const out = []
  for (const item of Array.isArray(years) ? years : []) {
    const year = validYearValue(item)
    if (year !== null && !out.includes(year)) out.push(year)
  }
  return out.sort((a, b) => b - a)
}

export function latestYear(options, fallback = null) {
  const normalized = normalizeYearOptions(options)
  return normalized.length ? normalized[0] : fallback
}

// 已明确给出/选定的年份始终保留；可用范围只补充真实年份，不把失败回退成全量。
export function mergeYearOptions(options, keepYears = []) {
  const out = normalizeYearOptions(options)
  const keep = Array.isArray(keepYears) ? keepYears : [keepYears]
  for (const item of keep) {
    const year = validYearValue(item)
    if (year !== null && !out.includes(year)) out.push(year)
  }
  return out.sort((a, b) => b - a)
}

export function rememberSuccessfulYear(key, year) {
  const value = validYearValue(year)
  if (value !== null) successfulYearByKey.set(String(key), value)
}

export function getRememberedYear(key) {
  const value = successfulYearByKey.get(String(key))
  return value === undefined ? null : value
}

export function preservedYearOptions(...candidates) {
  const out = []
  for (const candidate of candidates) {
    const year = validYearValue(candidate)
    if (year !== null && !out.includes(year)) out.push(year)
  }
  return out.sort((a, b) => b - a)
}

export async function loadYearOptions(signal) {
  try {
    const years = await fetchYears(signal)
    const options = normalizeYearOptions(years)
    if (!options.length) return { ok: false, options: [], error: new Error('年份列表为空') }
    return { ok: true, options, error: null }
  } catch (error) {
    if (signal?.aborted || error?.name === 'AbortError') throw error
    return { ok: false, options: [], error }
  }
}

export function yearAvailabilityErrorText(error, fallback = '年份列表暂不可用') {
  const message = error && error.message ? String(error.message).trim() : ''
  return message ? `${fallback}：${message}` : fallback
}
