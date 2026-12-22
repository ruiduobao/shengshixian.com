/*
 * 按需从 /api/features 读取要素原形，用于几何建议的“修订前”对照。
 *
 * 后端为避免重复存储几何，geometry 提案的 oldValue 为 null，
 * 仅在 newValue 中保存新的 GeoJSON geometry（JSON 字符串）。
 * 这里按 year/level/province 拉取 FeatureCollection，再按 featureId 匹配原要素。
 * 只读公开接口；不携带审阅口令；不对返回内容执行任何代码。
 */

import { sanitizePublicMessage } from '../publicErrors.js'

const YEAR_MIN = 1949
const YEAR_MAX = 2026
const LEVELS = new Set(['province', 'prefecture', 'county'])
const COLLECTION_CACHE_MAX = 2
const GEOMETRY_CACHE_MAX = 64

const collectionCache = new Map()
const geometryCache = new Map()

export class FeatureLookupError extends Error {
  constructor(message) {
    super(message)
    this.name = 'FeatureLookupError'
  }
}

function putCapped(map, key, value, max) {
  if (map.has(key)) map.delete(key)
  while (map.size >= max) {
    const oldest = map.keys().next().value
    if (oldest === undefined) break
    map.delete(oldest)
  }
  map.set(key, value)
}

export function geometryQueryFor(proposal) {
  if (!proposal || typeof proposal !== 'object') {
    return { error: '缺少建议信息，无法定位原要素。' }
  }
  const year = Number(proposal.year)
  if (!Number.isInteger(year) || year < YEAR_MIN || year > YEAR_MAX) {
    return { error: `年份「${proposal.year ?? ''}」无效，无法定位原要素。` }
  }
  const level = String(proposal.level ?? '').trim()
  if (!LEVELS.has(level)) {
    return { error: `行政级别「${proposal.level ?? ''}」无法识别，无法定位原要素。` }
  }
  let province = 'all'
  if (level !== 'province') {
    province = String(proposal.province ?? '').trim()
    if (!/^\d{6}$/.test(province)) {
      return { error: '省份代码不是六位数字，无法定位原要素。' }
    }
  }
  const featureId = String(proposal.featureId ?? '').trim()
  if (!featureId) {
    return { error: '缺少 featureId，无法定位原要素。' }
  }
  return { year, level, province, featureId }
}

async function readFeatureError(response) {
  let message = ''
  try {
    const text = await response.text()
    if (text && text.length <= 100_000) {
      try {
        const data = JSON.parse(text)
        if (data && typeof data === 'object' && typeof data.error === 'string') {
          message = sanitizePublicMessage(data.error, '').slice(0, 200)
        }
      } catch {
        /* ignore */
      }
    }
  } catch {
    message = ''
  }
  if (message) return new FeatureLookupError(message)
  if (response.status === 400) return new FeatureLookupError('要素查询参数无效，无法读取原几何。')
  if (response.status === 404) return new FeatureLookupError('未找到对应年份的要素数据。')
  if (response.status >= 500) return new FeatureLookupError('要素库暂时不可用，无法读取原几何。')
  return new FeatureLookupError(`要素接口返回错误（HTTP ${response.status}）。`)
}

export async function loadOriginalGeometry(proposal, { signal } = {}) {
  const info = geometryQueryFor(proposal)
  if (info.error) throw new FeatureLookupError(info.error)

  const geometryKey = `${info.year}|${info.level}|${info.province}|${info.featureId}`
  if (geometryCache.has(geometryKey)) return geometryCache.get(geometryKey)

  const queryKey = `${info.year}|${info.level}|${info.province}`
  let features = collectionCache.get(queryKey)
  if (!features) {
    const params = new URLSearchParams({
      year: String(info.year),
      level: info.level,
      province: info.province
    })
    let response
    try {
      response = await fetch(`/api/features?${params.toString()}`, {
        method: 'GET',
        headers: { Accept: 'application/json' },
        credentials: 'same-origin',
        cache: 'no-store',
        signal
      })
    } catch (error) {
      if (error && error.name === 'AbortError') throw error
      throw new FeatureLookupError('无法连接要素接口，请确认本机数据服务已启动。')
    }
    if (!response.ok) throw await readFeatureError(response)

    let data
    try {
      data = await response.json()
    } catch {
      throw new FeatureLookupError('要素接口返回了无法解析的内容。')
    }
    if (!data || data.type !== 'FeatureCollection' || !Array.isArray(data.features)) {
      throw new FeatureLookupError('要素接口返回格式不正确。')
    }
    features = data.features
    putCapped(collectionCache, queryKey, features, COLLECTION_CACHE_MAX)
  }

  const feature = features.find(item => {
    if (!item || typeof item !== 'object') return false
    const props = item.properties
    if (!props || typeof props !== 'object') return false
    return String(props.featureId ?? '') === info.featureId
  })
  if (!feature) {
    throw new FeatureLookupError(`未在 ${info.year} 年要素中找到 featureId 为「${info.featureId}」的原要素。`)
  }
  const geometry = feature.geometry
  if (!geometry || typeof geometry !== 'object') {
    throw new FeatureLookupError('原要素没有可用的几何数据。')
  }
  putCapped(geometryCache, geometryKey, geometry, GEOMETRY_CACHE_MAX)
  return geometry
}

export function clearFeatureCaches() {
  collectionCache.clear()
  geometryCache.clear()
}
