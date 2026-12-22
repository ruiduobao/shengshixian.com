/*
 * Atlas 双击下钻与真实父属筛选辅助（纯函数，无网络/DOM 副作用）。
 *
 * 边界：
 * - 省 -> 地级：只用同年地级要素的公开 provinceCode 真实字段匹配所选省，
 *   不使用代码前缀或名称猜测。
 * - 地级 -> 县级：优先使用同年轻量公开父属关系（compact.v1，按 featureId 绑定）。
 *   只有父级身份/年份/省份一致、已载入范围完整、真实 childCount 已知且与关系子项
 *   数量一致、全部子项都已载入时才过滤；关系缺失、不完整、漏父级或渐进加载中均
 *   保留省内列表，由 Atlas 框定所选地级并明确提示无法唯一绑定。
 * - 关系明确标注 no_lower_level（真实 childCount=0 且无漏父级）时才返回空下级。
 * - 所有筛选都校验 feature.year 与当前选择年份一致，跨年父属不复用。
 */

export const DRILL_PARENT_LEVELS = Object.freeze(['province', 'prefecture'])

export const DRILL_NOTICE_UNBOUND = '无法唯一绑定所选地级的当年下辖县区：已保留省内全部县区并框定所选地级范围。'
export const DRILL_NOTICE_NO_LOWER_LEVEL = '所选地级在当年没有下辖县级单位。'

export function nextDrillLevel(level) {
  if (level === 'province') return 'prefecture'
  if (level === 'prefecture') return 'county'
  return ''
}

export function drillLevelLabel(level) {
  return level === 'province' ? '省级' : level === 'prefecture' ? '地级' : level === 'county' ? '县级' : ''
}

export function normalizeDrillLevel(value) {
  const text = String(value == null ? '' : value).trim().toLowerCase()
  return DRILL_PARENT_LEVELS.includes(text) ? text : ''
}

function isObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
}

function featureProperties(feature) {
  return feature && isObject(feature.properties) ? feature.properties : (isObject(feature) ? feature : {})
}

function featureLevel(feature) {
  if (!feature || typeof feature !== 'object') return ''
  const props = featureProperties(feature)
  return String(feature.level ?? props.level ?? '').trim()
}

function featureYear(feature) {
  if (!feature || typeof feature !== 'object') return null
  const props = featureProperties(feature)
  const raw = feature.year ?? props.year
  if (raw === null || raw === undefined || String(raw).trim() === '') return null
  const n = Number(raw)
  return Number.isInteger(n) ? n : null
}

function featureProvinceCode(feature) {
  if (!feature || typeof feature !== 'object') return ''
  const props = featureProperties(feature)
  return String(feature.provinceCode ?? props.provinceCode ?? '').trim()
}

function validSixCode(code) {
  return /^\d{6}$/.test(String(code || '').trim())
}

function sameYear(feature, year) {
  if (year === null || year === undefined || String(year).trim() === '') return true
  const fy = featureYear(feature)
  if (fy === null) return false
  return fy === Number(year)
}

export function prefectureBelongsToProvince(prefecture, parentCode, year = null) {
  if (!prefecture || featureLevel(prefecture) !== 'prefecture') return false
  if (!sameYear(prefecture, year)) return false
  const expected = String(parentCode || '').trim()
  if (!validSixCode(expected)) return false
  const actual = featureProvinceCode(prefecture)
  // 只认公开 provinceCode 真实字段；字段缺失/不一致均不按代码前缀或名称猜测。
  return validSixCode(actual) && actual === expected
}

function compactRelation(doc) {
  return Boolean(
    doc && typeof doc === 'object'
      && doc.schema === 'ctamap.public-parent-relation.compact.v1'
      && isObject(doc.prefectures) && isObject(doc.counties)
  )
}

function knownChildCount(entry) {
  if (!entry || !isObject(entry) || !Object.prototype.hasOwnProperty.call(entry, 'childCount')) return null
  const raw = entry.childCount
  if (raw === null || raw === undefined) return null
  if (typeof raw === 'string' && raw.trim() === '') return null
  const count = Number(raw)
  return Number.isInteger(count) && count >= 0 ? count : null
}

function relationHasUnknownParentCounty(doc) {
  if (!compactRelation(doc)) return false
  return Object.values(doc.counties || {}).some((entry) => (
    isObject(entry) && String(entry.relationStatus || '') === 'unknown_parent_row_missing'
  ))
}

function relationChildIds(doc, parentId) {
  const allowed = new Set()
  if (!compactRelation(doc)) return allowed
  for (const [countyId, entry] of Object.entries(doc.counties)) {
    if (!isObject(entry)) continue
    if (String(entry.relationStatus || '') !== 'resolved_prefecture') continue
    if (String(entry.parentFeatureId || '') !== String(parentId)) continue
    allowed.add(String(countyId))
  }
  return allowed
}

function unboundResult(list, frameFeature = null) {
  return { features: list, binding: 'unbound', notice: DRILL_NOTICE_UNBOUND, frameFeature }
}

/**
 * 解析当前层级的下钻筛选结果。
 * @returns {{ features: Array, binding: string, notice: string, frameFeature: object|null }}
 * binding: none | resolved | no_lower_level | unbound | year_mismatch
 */
export function resolveDrillFeatures(features, {
  level = '',
  year = null,
  drillParent = null,
  parentFeature = null,
  relationDoc = null,
  provinceCode = '',
  relationProvinceCode = '',
  complete = true,
  loading = false,
  loadedScopeValid = true
} = {}) {
  const list = Array.isArray(features) ? features : []
  if (!drillParent || !drillParent.level) {
    return { features: list, binding: 'none', notice: '', frameFeature: null }
  }
  const parentLevel = normalizeDrillLevel(drillParent.level)
  if (!parentLevel) {
    return { features: list, binding: 'none', notice: '', frameFeature: null }
  }
  const expectedLevel = nextDrillLevel(parentLevel)
  if (!expectedLevel || String(level || '') !== expectedLevel) {
    return { features: list, binding: 'none', notice: '', frameFeature: null }
  }
  const targetYear = year !== null && year !== undefined && String(year).trim() !== ''
    ? Number(year)
    : (drillParent.year != null ? Number(drillParent.year) : null)
  if (drillParent.year != null && targetYear != null && Number(drillParent.year) !== targetYear) {
    return { features: [], binding: 'year_mismatch', notice: '', frameFeature: null }
  }
  if (targetYear != null && !Number.isInteger(targetYear)) {
    return { features: [], binding: 'year_mismatch', notice: '', frameFeature: null }
  }

  if (parentLevel === 'province') {
    const parentCode = String(drillParent.code || drillParent.provinceCode || '').trim()
    if (!validSixCode(parentCode)) return unboundResult(list, parentFeature)
    const filtered = list.filter((feature) => (
      feature && featureLevel(feature) === 'prefecture'
        && sameYear(feature, targetYear)
        && prefectureBelongsToProvince(feature, parentCode, targetYear)
    ))
    return { features: filtered, binding: 'resolved', notice: '', frameFeature: null }
  }

  // prefecture -> county
  const parentId = String(drillParent.featureId || '')
  const expectedProvince = String(provinceCode || drillParent.provinceCode || '').trim()
  const relationProvince = String(relationProvinceCode || '').trim()
  const parentFeatureMatches = Boolean(
    parentId && parentFeature
      && featureLevel(parentFeature) === 'prefecture'
      && String(parentFeature.featureId || '') === parentId
      && (targetYear == null || sameYear(parentFeature, targetYear))
      && (!validSixCode(expectedProvince) || !validSixCode(featureProvinceCode(parentFeature))
        || featureProvinceCode(parentFeature) === expectedProvince)
  )
  if (!parentFeatureMatches || complete === false || loading === true || loadedScopeValid === false) {
    return unboundResult(list, parentFeature)
  }
  if (!compactRelation(relationDoc)) return unboundResult(list, parentFeature)
  if (targetYear == null || Number(relationDoc.year) !== targetYear) return unboundResult(list, parentFeature)
  if (!validSixCode(expectedProvince) || !validSixCode(relationProvince)
    || relationProvince !== expectedProvince) return unboundResult(list, parentFeature)

  const prefEntry = relationDoc.prefectures[parentId]
  if (!isObject(prefEntry)) return unboundResult(list, parentFeature)
  const childCount = knownChildCount(prefEntry)
  const explicitNoLower = prefEntry.noLowerLevel === true
    && String(prefEntry.childrenStatus || '') === 'no_lower_level'
    && childCount === 0
  if (explicitNoLower && !relationHasUnknownParentCounty(relationDoc)) {
    return { features: [], binding: 'no_lower_level', notice: DRILL_NOTICE_NO_LOWER_LEVEL, frameFeature: null }
  }
  // childCount 未知（null/空串/缺失）或关系文件漏父级时不得判无下级；保留省内列表。
  if (childCount === null || childCount <= 0) return unboundResult(list, parentFeature)

  const allowed = relationChildIds(relationDoc, parentId)
  // allowed 部分命中/关系文件不完整时不能截掉下级；保留省内列表。
  if (allowed.size !== childCount) return unboundResult(list, parentFeature)
  const loadedCounties = list.filter((feature) => (
    feature && featureLevel(feature) === 'county' && sameYear(feature, targetYear)
  ))
  const loadedIds = new Set(loadedCounties.map((feature) => String(feature.featureId || '')))
  for (const id of allowed) {
    if (!loadedIds.has(id)) return unboundResult(list, parentFeature)
  }
  const filtered = loadedCounties.filter((feature) => allowed.has(String(feature.featureId || '')))
  if (filtered.length !== childCount) return unboundResult(list, parentFeature)
  return { features: filtered, binding: 'resolved', notice: '', frameFeature: null }
}

/** 兼容旧调用：仅返回筛选后的要素数组。 */
export function filterFeaturesForDrill(features, options = {}) {
  return resolveDrillFeatures(features, options).features
}

export function drillReturnTarget(drillParent, { provinceName = '' } = {}) {
  if (!drillParent || !drillParent.level) return null
  const parentLevel = normalizeDrillLevel(drillParent.level)
  if (parentLevel === 'province') {
    return {
      level: 'province',
      province: 'all',
      label: '返回省级',
      title: '返回全国省级地图'
    }
  }
  if (parentLevel === 'prefecture') {
    const code = validSixCode(drillParent.provinceCode) ? String(drillParent.provinceCode) : 'all'
    return {
      level: 'prefecture',
      province: code,
      label: '返回地级',
      title: code === 'all' ? '返回地级地图' : `返回${provinceName || code}地级地图`
    }
  }
  return null
}
