/*
 * 提交线索页的纯数据契约：URL 关联、表单校验、附件校验与响应白名单。
 * 只导出页面需要的字段，忽略接口中未约定的内部字段。
 */

export const MAX_FILE_BYTES = 16 * 1024 * 1024
export const MAX_FILE_LABEL = '16 MiB'
export const ALLOWED_FILE_LABEL = 'ZIP、7z、RAR、GeoJSON、GPKG、PDF、PNG、JPEG'
export const ALLOWED_EXTENSIONS = Object.freeze([
  'zip',
  '7z',
  'rar',
  'geojson',
  'json',
  'gpkg',
  'pdf',
  'png',
  'jpg',
  'jpeg'
])
export const ALLOWED_ACCEPT = Object.freeze([
  '.zip',
  '.7z',
  '.rar',
  '.geojson',
  '.json',
  '.gpkg',
  '.pdf',
  '.png',
  '.jpg',
  '.jpeg',
  'application/zip',
  'application/x-7z-compressed',
  'application/vnd.rar',
  'application/x-rar-compressed',
  'application/geo+json',
  'application/json',
  'application/geopackage+sqlite3',
  'application/pdf',
  'image/png',
  'image/jpeg'
].join(','))

export const LEVEL_OPTIONS = Object.freeze([
  { value: 'province', label: '省级' },
  { value: 'prefecture', label: '地级' },
  { value: 'county', label: '县级' }
])

export const STATUS_FILTERS = Object.freeze([
  { key: 'all', label: '全部' },
  { key: 'pending', label: '待审核' },
  { key: 'accepted', label: '已采纳' },
  { key: 'rejected', label: '未采纳' }
])

export const FORM_FIELDS = Object.freeze([
  'description',
  'source',
  'year',
  'level',
  'province',
  'featureId',
  'name'
])

export const MAP_FIELDS = Object.freeze(['year', 'level', 'province', 'featureId', 'name'])

export const FIELD_MAX = Object.freeze({
  description: 5000,
  source: 1000,
  year: 4,
  level: 20,
  province: 64,
  featureId: 160,
  name: 200
})

/** 清理任意文本：去掉控制字符，按需保留换行，并限制长度。 */
export function cleanText(value, max = 0, options = {}) {
  const multiline = Boolean(options && options.multiline)
  let text
  if (typeof value === 'string') text = value
  else if (typeof value === 'number' && Number.isFinite(value)) text = String(value)
  else if (typeof value === 'boolean' || typeof value === 'bigint') text = String(value)
  else return ''
  if (!text) return ''
  text = text.replace(/\r\n?/g, '\n')
  if (multiline) {
    text = text.replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F-\u009F]/g, '')
  } else {
    text = text.replace(/[\u0000-\u001F\u007F-\u009F]+/g, ' ').replace(/\s+/g, ' ')
  }
  text = text.trim()
  if (max > 0 && text.length > max) text = text.slice(0, max)
  return text
}

export function cleanFileName(value, max = 255) {
  let name = cleanText(value, max)
  name = name.replace(/^.*[\\/]/, '')
  return name
}

export function normalizeLevel(value) {
  const text = cleanText(value, 32).toLowerCase()
  if (!text) return ''
  if (text === 'province' || text === '省级' || text === '省' || text === 'sheng') return 'province'
  if (
    text === 'prefecture' ||
    text === 'prefecture-level' ||
    text === '地级' ||
    text === '地级市' ||
    text === '市级' ||
    text === '市' ||
    text === 'shi'
  ) {
    return 'prefecture'
  }
  if (text === 'county' || text === '县级' || text === '县' || text === 'xian') return 'county'
  return ''
}

export function levelLabel(level) {
  const key = normalizeLevel(level)
  const found = LEVEL_OPTIONS.find(item => item.value === key)
  return found ? found.label : cleanText(level, 32)
}

export function normalizeYear(value) {
  const text = cleanText(value, 16)
  if (!/^\d{4}$/.test(text)) return ''
  const year = Number(text)
  return year >= 1949 && year <= 2026 ? text : ''
}

export function statusLabel(status) {
  if (status === 'pending') return '待审核'
  if (status === 'accepted') return '已采纳'
  if (status === 'rejected') return '未采纳'
  return '状态待确认'
}

export function createEmptyFields() {
  return {
    description: '',
    source: '',
    year: '',
    level: '',
    province: '',
    featureId: '',
    name: ''
  }
}

/** 仅按表单字段白名单复制并清理草稿，不携带文件或未知属性。 */
export function sanitizeFields(raw) {
  const source = raw && typeof raw === 'object' && !Array.isArray(raw) ? raw : {}
  return {
    description: cleanText(source.description, FIELD_MAX.description, { multiline: true }),
    source: cleanText(source.source, FIELD_MAX.source),
    year: cleanText(source.year, FIELD_MAX.year),
    level: normalizeLevel(source.level),
    province: cleanText(source.province, FIELD_MAX.province),
    featureId: cleanText(source.featureId, FIELD_MAX.featureId),
    name: cleanText(source.name, FIELD_MAX.name)
  }
}

export function hasFieldContent(fields) {
  const source = fields && typeof fields === 'object' ? fields : {}
  return FORM_FIELDS.some(key => Boolean(cleanText(source[key], 0, key === 'description' ? { multiline: true } : undefined)))
}

/**
 * 解析地图页 URL 中的关联参数。
 * 返回白名单字段与 hasContext；无效年份、未知层级、all 省份会被忽略。
 */
export function parseMapContext(search) {
  let params
  try {
    params = search instanceof URLSearchParams ? search : new URLSearchParams(typeof search === 'string' ? search : '')
  } catch {
    params = new URLSearchParams()
  }
  const rawProvince = cleanText(params.get('province'), FIELD_MAX.province)
  const province = rawProvince.toLowerCase() === 'all' ? '' : rawProvince
  const result = {
    year: normalizeYear(params.get('year')),
    level: normalizeLevel(params.get('level')),
    province,
    featureId: cleanText(params.get('featureId'), FIELD_MAX.featureId),
    name: cleanText(params.get('name'), FIELD_MAX.name)
  }
  const hasContext = MAP_FIELDS.some(key => Boolean(result[key]))
  return { ...result, hasContext }
}

/** 登录页地址：仅接受站内路径，returnTo 带回当前路径与查询参数。 */
export function buildLoginHref(location) {
  const info = location && typeof location === 'object' ? location : {}
  let pathname = typeof info.pathname === 'string' ? info.pathname.trim() : ''
  if (!pathname || !pathname.startsWith('/')) pathname = '/clues/'
  if (pathname.startsWith('//')) pathname = `/${pathname.replace(/^\/+/, '')}`
  let search = typeof info.search === 'string' ? info.search : ''
  if (search && !search.startsWith('?')) search = `?${search}`
  const returnTo = `${pathname}${search}`.replace(/[\u0000-\u001F\u007F]/g, '')
  return `/login/?returnTo=${encodeURIComponent(returnTo)}`
}

export function fileExtension(name) {
  const base = cleanFileName(name, 255)
  if (!base) return ''
  const dot = base.lastIndexOf('.')
  if (dot <= 0 || dot === base.length - 1) return ''
  return base.slice(dot + 1).toLowerCase()
}

export function formatBytes(value) {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) return '—'
  if (value < 1024) return `${Math.round(value)} B`
  const units = ['KB', 'MB', 'GB', 'TB']
  let number = value
  let index = -1
  do {
    number /= 1024
    index += 1
  } while (number >= 1024 && index < units.length - 1)
  const text = number >= 100 ? String(Math.round(number)) : number.toFixed(1).replace(/\.0$/, '')
  return `${text} ${units[index]}`
}

export function formatDate(value) {
  const text = cleanText(value, 80)
  if (!text) return '—'
  const date = new Date(text)
  if (Number.isNaN(date.getTime())) return text
  const pad = number => String(number).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

/** 附件校验：扩展名白名单 + 单个文件大小上限（16 MiB）。 */
export function validateAttachment(file) {
  if (!file || typeof file !== 'object') {
    return { ok: false, message: '请选择要上传的附件。' }
  }
  const name = typeof file.name === 'string' ? file.name.trim() : ''
  if (!name || !cleanFileName(name, 255)) {
    return { ok: false, message: '附件名称无效，请重新选择。' }
  }
  const extension = fileExtension(name)
  if (!ALLOWED_EXTENSIONS.includes(extension)) {
    return { ok: false, message: `不支持该附件格式。仅支持 ${ALLOWED_FILE_LABEL}。` }
  }
  const size = Number(file.size)
  if (!Number.isFinite(size) || size <= 0) {
    return { ok: false, message: '附件为空文件，请重新选择。' }
  }
  if (size > MAX_FILE_BYTES) {
    return { ok: false, message: `附件过大（${formatBytes(size)}），单个文件不能超过 ${MAX_FILE_LABEL}。` }
  }
  return { ok: true, message: '' }
}

/** 表单校验：描述必填；其余可选字段逐一清理并校验。 */
export function validateClueForm(raw) {
  const source = raw && typeof raw === 'object' && !Array.isArray(raw) ? raw : {}
  const errors = {}
  const descriptionRaw =
    typeof source.description === 'string' ? source.description.replace(/\r\n?/g, '\n').trim() : ''
  if (!descriptionRaw) errors.description = '请填写线索描述。'
  else if (descriptionRaw.length > FIELD_MAX.description) {
    errors.description = `线索描述请控制在 ${FIELD_MAX.description} 字以内。`
  }

  const sourceRaw = typeof source.source === 'string' ? source.source.trim() : ''
  if (sourceRaw.length > FIELD_MAX.source) {
    errors.source = `资料来源请控制在 ${FIELD_MAX.source} 字以内。`
  }
  const yearRaw =
    typeof source.year === 'string' || typeof source.year === 'number' ? String(source.year).trim() : ''
  if (yearRaw) {
    const year = Number(yearRaw)
    if (!/^\d{4}$/.test(yearRaw) || year < 1949 || year > 2026) {
      errors.year = '年份请填写 1949–2026 之间的四位数字，或留空。'
    }
  }
  const levelRaw = cleanText(source.level, 32)
  const level = normalizeLevel(levelRaw)
  if (levelRaw && !level) errors.level = '请选择有效的层级。'

  const provinceRaw = typeof source.province === 'string' ? source.province.trim() : ''
  if (provinceRaw.length > FIELD_MAX.province) {
    errors.province = `省份信息请控制在 ${FIELD_MAX.province} 字以内。`
  }
  const featureRaw = typeof source.featureId === 'string' ? source.featureId.trim() : ''
  if (featureRaw.length > FIELD_MAX.featureId) {
    errors.featureId = `要素 ID 请控制在 ${FIELD_MAX.featureId} 字以内。`
  }
  const nameRaw = typeof source.name === 'string' ? source.name.trim() : ''
  if (nameRaw.length > FIELD_MAX.name) {
    errors.name = `地名请控制在 ${FIELD_MAX.name} 字以内。`
  }

  const ok = Object.keys(errors).length === 0
  const data = {
    description: cleanText(descriptionRaw, FIELD_MAX.description, { multiline: true }),
    source: cleanText(sourceRaw, FIELD_MAX.source),
    year: yearRaw,
    level,
    province: cleanText(provinceRaw, FIELD_MAX.province),
    featureId: cleanText(featureRaw, FIELD_MAX.featureId),
    name: cleanText(nameRaw, FIELD_MAX.name)
  }
  const firstKey = Object.keys(errors)[0] || ''
  return { ok, errors, data, message: firstKey ? errors[firstKey] : '' }
}

/** 构造 multipart 请求体；空的选填字段不发送。 */
export function buildFormData(data, file) {
  const source = data && typeof data === 'object' && !Array.isArray(data) ? data : {}
  const form = new FormData()
  form.append('description', cleanText(source.description, FIELD_MAX.description, { multiline: true }))
  const values = {
    source: cleanText(source.source, FIELD_MAX.source),
    year: cleanText(source.year, FIELD_MAX.year),
    level: normalizeLevel(source.level),
    province: cleanText(source.province, FIELD_MAX.province),
    featureId: cleanText(source.featureId, FIELD_MAX.featureId),
    name: cleanText(source.name, FIELD_MAX.name)
  }
  for (const key of ['source', 'year', 'level', 'province', 'featureId', 'name']) {
    if (values[key]) form.append(key, values[key])
  }
  if (file && typeof file === 'object') {
    form.append('file', file, cleanFileName(file.name, 255) || 'attachment')
  }
  return form
}

/** 单条线索白名单归一化：不保留接口返回的任何额外内部字段。 */
export function normalizeClue(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const rawId = raw.id
  if (typeof rawId !== 'string' && typeof rawId !== 'number') return null
  const id = cleanText(rawId, 160)
  if (!id) return null

  const statusText = cleanText(raw.status, 24).toLowerCase()
  const status = statusText === 'pending' || statusText === 'accepted' || statusText === 'rejected'
    ? statusText
    : 'unknown'

  let file = null
  if (raw.file && typeof raw.file === 'object' && !Array.isArray(raw.file)) {
    const fileName = cleanFileName(raw.file.name, 255)
    const rawSize = Number(raw.file.size)
    file = {
      name: fileName || '附件',
      size: Number.isFinite(rawSize) && rawSize >= 0 ? Math.floor(rawSize) : 0
    }
  }

  return {
    id,
    description: cleanText(raw.description, 20000, { multiline: true }),
    source: cleanText(raw.source, 4000),
    year: cleanText(raw.year, 16),
    level: cleanText(raw.level, 32),
    province: cleanText(raw.province, 100),
    featureId: cleanText(raw.featureId, 160),
    name: cleanText(raw.name, 200),
    createdAt: cleanText(raw.createdAt, 80),
    status,
    file,
    reviewReason: cleanText(raw.reviewReason, 4000, { multiline: true })
  }
}

/** GET /api/clues 的 {items:[...]} 列表归一化；格式不对返回 null。 */
export function normalizeClueItems(data) {
  if (!data || typeof data !== 'object' || Array.isArray(data) || !Array.isArray(data.items)) return null
  return data.items.map(normalizeClue).filter(Boolean)
}

/** 清理服务端错误文本，避免换行、控制字符或超长内容破坏页面。 */
export function sanitizeErrorText(value, fallback = '操作未完成，请稍后重试。') {
  const text = cleanText(value, 300)
  return text || fallback
}
