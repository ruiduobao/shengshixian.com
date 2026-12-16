/*
 * 审阅面板的展示格式化辅助：所有输出均为纯文本，交给 Vue 插值转义，
 * 绝不拼装 HTML，也不把 API 返回值当作链接地址。
 */

import { parseGeometryValue, summarizeShape } from './geometry.js'

export const STATUS_META = {
  pending: { label: '待审', tone: 'pending' },
  accepted: { label: '已采纳', tone: 'accepted' },
  rejected: { label: '已驳回', tone: 'rejected' }
}

const LEVEL_LABELS = {
  province: '省级',
  provincial: '省级',
  province_level: '省级',
  provincelevel: '省级',
  city: '地级',
  prefecture: '地级',
  prefecture_level: '地级',
  prefecturelevel: '地级',
  county: '县级',
  county_level: '县级',
  countylevel: '县级',
  district: '县级',
  town: '乡级',
  township: '乡级',
  village: '村级'
}

const FIELD_LABELS = {
  name: '名称',
  names: '名称',
  english: '英文名',
  englishname: '英文名',
  english_name: '英文名',
  level: '行政级别',
  province: '所属省份',
  provincename: '所属省份',
  province_name: '所属省份',
  provincecode: '省份代码',
  province_code: '省份代码',
  featureid: '要素 ID',
  feature_id: '要素 ID',
  parent: '上级区划',
  parentid: '上级区划',
  parent_id: '上级区划',
  parentname: '上级区划',
  code: '区划代码',
  adcode: '区划代码',
  geometry: '几何',
  geom: '几何',
  geoms: '几何',
  shape: '几何',
  type: '类型',
  note: '备注',
  remark: '备注',
  year: '年份',
  status: '状态',
  area: '面积',
  population: '人口',
  centroid: '中心点',
  bbox: '外包框'
}

const GEOMETRY_FIELDS = new Set(['geometry', 'geom', 'geoms', 'shape', 'footprint', 'coordinates'])
const GEOMETRY_TYPES = new Set([
  'Point',
  'MultiPoint',
  'LineString',
  'MultiLineString',
  'Polygon',
  'MultiPolygon',
  'GeometryCollection',
  'Feature',
  'FeatureCollection'
])
const WKT_RE = /^(?:SRID=\d+;\s*)?(?:POINT|LINESTRING|POLYGON|MULTIPOINT|MULTILINESTRING|MULTIPOLYGON|GEOMETRYCOLLECTION)\b/i

export function fieldIsGeometry(field) {
  if (field === null || field === undefined) return false
  return GEOMETRY_FIELDS.has(String(field).trim().toLowerCase())
}

export function clipText(value, max = 200) {
  const raw = value === null || value === undefined ? '' : String(value)
  const limit = Math.max(1, max)
  return {
    text: raw.length > limit ? raw.slice(0, limit) : raw,
    truncated: raw.length > limit,
    total: raw.length
  }
}

export function formatInteger(value) {
  const n = Number(value)
  if (!Number.isFinite(n)) return String(value ?? '')
  try {
    return n.toLocaleString('zh-CN')
  } catch {
    return String(n)
  }
}

export function normalizeStatus(status) {
  const key = typeof status === 'string' ? status.trim().toLowerCase() : ''
  return STATUS_META[key] ? key : 'unknown'
}

export function statusLabel(status) {
  const key = normalizeStatus(status)
  if (STATUS_META[key]) return STATUS_META[key].label
  const raw = typeof status === 'string' ? status.trim() : ''
  return raw ? clipText(raw, 16).text : '未知状态'
}

export function statusTone(status) {
  const key = normalizeStatus(status)
  return STATUS_META[key] ? STATUS_META[key].tone : 'unknown'
}

export function levelLabel(level) {
  if (level === null || level === undefined || level === '') return '级别未填'
  const raw = String(level)
  const key = raw.trim().toLowerCase()
  return LEVEL_LABELS[key] || clipText(raw, 24).text
}

export function fieldLabel(field) {
  if (field === null || field === undefined || field === '') return '未标注字段'
  const raw = String(field)
  const key = raw.trim().toLowerCase()
  return FIELD_LABELS[key] || clipText(raw, 28).text
}

export function formatDateTime(value) {
  if (value === null || value === undefined || value === '') return ''
  const text = typeof value === 'string' ? value.trim() : String(value)
  if (!text) return ''
  const date = new Date(typeof value === 'number' ? value : text)
  if (Number.isNaN(date.getTime())) return clipText(text, 40).text
  try {
    return new Intl.DateTimeFormat('zh-CN', {
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      hour12: false
    })
      .format(date)
      .replace(/\//g, '-')
  } catch {
    return clipText(text, 40).text
  }
}

/**
 * 有长度上限的 JSON 预览：不会对巨型坐标数组做完整字符串化。
 */
export function stringifyBounded(value, maxChars = 1500, maxDepth = 6) {
  const limit = Math.max(64, maxChars)
  const state = { out: '', truncated: false, seen: new WeakSet() }

  function append(text) {
    if (state.truncated) return
    const remain = limit - state.out.length
    if (text.length <= remain) {
      state.out += text
    } else {
      state.out += text.slice(0, Math.max(0, remain))
      state.truncated = true
    }
  }

  function walk(v, depth) {
    if (state.truncated) return
    if (v === null) {
      append('null')
      return
    }
    const type = typeof v
    if (type === 'string') {
      if (v.length > limit) {
        append(JSON.stringify(v.slice(0, limit)))
        state.truncated = true
      } else {
        append(JSON.stringify(v))
      }
      return
    }
    if (type === 'number') {
      append(Number.isFinite(v) ? String(v) : JSON.stringify(String(v)))
      return
    }
    if (type === 'boolean') {
      append(v ? 'true' : 'false')
      return
    }
    if (type === 'bigint') {
      append(String(v))
      return
    }
    if (type === 'undefined') {
      append('null')
      return
    }
    if (type === 'function' || type === 'symbol') {
      append(JSON.stringify(`[${type}]`))
      return
    }
    if (depth >= maxDepth) {
      state.truncated = true
      append('"…"')
      return
    }
    if (state.seen.has(v)) {
      append('"[循环引用]"')
      return
    }
    state.seen.add(v)

    if (Array.isArray(v)) {
      append('[')
      const maxItems = 2000
      for (let i = 0; i < v.length; i++) {
        if (state.truncated) break
        if (i) append(',')
        if (i >= maxItems) {
          state.truncated = true
          break
        }
        walk(v[i], depth + 1)
      }
      append(state.truncated ? '…' : ']')
    } else {
      let keys
      try {
        keys = Object.keys(v)
      } catch {
        keys = []
      }
      append('{')
      const maxKeys = 1000
      for (let i = 0; i < keys.length; i++) {
        if (state.truncated) break
        if (i) append(',')
        if (i >= maxKeys) {
          state.truncated = true
          break
        }
        const key = keys[i]
        append(JSON.stringify(key))
        append(':')
        let child
        try {
          child = v[key]
        } catch {
          child = '[不可读取]'
        }
        walk(child, depth + 1)
      }
      append(state.truncated ? '…' : '}')
    }
  }

  walk(value, 0)
  if (state.truncated && !state.out.endsWith('…')) state.out += '…'
  return { text: state.out, truncated: state.truncated }
}

export function rawValuePreview(value, maxChars = 2000) {
  if (typeof value === 'string') {
    return {
      text: value.slice(0, maxChars),
      truncated: value.length > maxChars,
      total: value.length
    }
  }
  const bounded = stringifyBounded(value, maxChars)
  return { text: bounded.text, truncated: bounded.truncated, total: null }
}

/**
 * 把一个值归档，供左右两栏与几何对照使用。
 * 几何最多解析 4 MB 文本，其余情况降级为纯文本/有界 JSON。
 */
export function analyzeValue(value) {
  if (value === null || value === undefined) {
    return { kind: 'empty', empty: true, geometry: false, shape: null, stats: null, raw: null }
  }
  if (typeof value === 'string' && value.trim() === '') {
    return { kind: 'empty', empty: true, geometry: false, shape: null, stats: null, raw: null }
  }

  const shape = parseGeometryValue(value)
  if (shape) {
    const stats = summarizeShape(shape)
    return {
      kind: 'geometry',
      empty: false,
      geometry: true,
      shape,
      stats,
      raw: rawValuePreview(value, 2000)
    }
  }

  if (typeof value === 'string') {
    return { kind: 'text', empty: false, geometry: false, text: value }
  }
  if (typeof value === 'number') {
    return { kind: 'number', empty: false, geometry: false, text: String(value) }
  }
  if (typeof value === 'boolean') {
    return { kind: 'boolean', empty: false, geometry: false, text: value ? 'true' : 'false' }
  }
  if (typeof value === 'object') {
    const bounded = stringifyBounded(value, 1500)
    return {
      kind: 'json',
      empty: false,
      geometry: false,
      jsonText: bounded.text,
      jsonTruncated: bounded.truncated
    }
  }
  return { kind: 'text', empty: false, geometry: false, text: String(value) }
}

function looksLikeCoordArray(value) {
  if (!Array.isArray(value) || !value.length) return false
  if (value.length >= 2 && typeof value[0] === 'number' && typeof value[1] === 'number') return true
  const first = value[0]
  if (!Array.isArray(first)) return false
  if (typeof first[0] === 'number') return true
  return Array.isArray(first[0])
}

function looksLikeGeometryText(text) {
  if (!text) return false
  if (WKT_RE.test(text)) return true
  if (text.charCodeAt(0) === 123) {
    // 只做轻量文本判断，列表里不解析大 JSON
    const head = text.slice(0, 160)
    return /"type"\s*:\s*"(?:Point|MultiPoint|LineString|MultiLineString|Polygon|MultiPolygon|GeometryCollection|Feature|FeatureCollection)"/.test(head)
  }
  return false
}

/** 列表卡片用的轻量摘要：不解析几何，只给类型标签或截断文本。 */
export function previewValue(value, field) {
  if (value === null || value === undefined) return { text: '空', geometry: false }
  if (typeof value === 'string') {
    const trimmed = value.trim()
    if (!trimmed) return { text: '空', geometry: false }
    if (fieldIsGeometry(field)) return { text: '几何', geometry: true }
    if (looksLikeGeometryText(trimmed)) return { text: '几何', geometry: true }
    const singleLine = trimmed.replace(/\s+/g, ' ')
    return { text: clipText(singleLine, 22).text, geometry: false }
  }
  if (Array.isArray(value)) {
    if (looksLikeCoordArray(value)) return { text: '几何', geometry: true }
    return { text: '数组', geometry: false }
  }
  if (typeof value === 'object') {
    const type = typeof value.type === 'string' ? value.type : ''
    if (GEOMETRY_TYPES.has(type)) return { text: '几何', geometry: true }
    return { text: '对象', geometry: false }
  }
  return { text: clipText(String(value), 22).text, geometry: false }
}
