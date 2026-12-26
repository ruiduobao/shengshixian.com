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

/** 访客联系方式上限：用户名为公开显示名，邮箱仅用于回复联系且永不在页面公开。 */
export const GUEST_FIELD_MAX = Object.freeze({
  username: 60,
  email: 254
})

export const PUBLIC_FIELD_MAX = Object.freeze({
  publicBody: 5000,
  publicAuthor: 120,
  publicTime: 120,
  publicSource: 1000,
  publicSourceUrl: 2000,
  sourceKey: 200,
  parentSourceKey: 200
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

const EMAIL_SHAPE = /^[^\s@<>()[\],;:\\"]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$/
const EMAIL_LOCAL_MAX = 64
const CONTACT_CONTROL = /[\u0000-\u001F\u007F-\u009F]/
const CONTACT_INVISIBLE = /[\u200B-\u200F\u202A-\u202E\u2060-\u2064\uFEFF]/
// 与 cloud/guest-access.mjs 和 components/GuestContact.vue 一致的保留名：只挡冒充站点/管理员的用法。
const RESERVED_USERNAME_PREFIXES = ['ctamap', '官方', '管理员', '站长', '审核员']
const RESERVED_USERNAME_EXACT = new Set(['系统', '版主', '客服', 'root', 'sysop'])
const RESERVED_USERNAME_PARTS = ['ctamap', 'moderator', 'webmaster']
const RESERVED_USERNAME_WORDS = new Set([
  'root', 'system', 'sysop', 'support', 'staff', 'owner', 'reviewer',
  'administrator', 'admin', 'servicedesk', 'helpdesk', 'operator', 'manager', 'official'
])

function reservedUsername(value) {
  const folded = value.toLowerCase()
  if (RESERVED_USERNAME_EXACT.has(folded)) return true
  if (RESERVED_USERNAME_PREFIXES.some(prefix => folded.startsWith(prefix))) return true
  const bare = folded.replace(/[_\-.·•・~～]+/g, '').replace(/[\s\-_]+(team|group|account)$/i, '')
  if (RESERVED_USERNAME_WORDS.has(bare)) return true
  return RESERVED_USERNAME_PARTS.some(part => bare.includes(part))
}

/**
 * 所有访客只需留下用户名与邮箱，不要求登录或任何账号身份。
 * 用户名会公开显示（1–60 字，不含空白与控制字符、不得冒充官方）；
 * 邮箱仅用于回复联系，≤254 字符、单个 @ 且点分域名，不进入公开模型。
 * 口径与 components/GuestContact.vue、cloud/guest-access.mjs 的 readContact 一致。
 */
export function validateGuestContact(raw) {
  const source = raw && typeof raw === 'object' && !Array.isArray(raw) ? raw : {}
  const errors = {}
  const usernameRaw = typeof source.username === 'string' ? source.username.trim() : ''
  const username = cleanText(usernameRaw, GUEST_FIELD_MAX.username)
  if (!usernameRaw) errors.username = '请填写用户名。'
  else if (usernameRaw.length > GUEST_FIELD_MAX.username) {
    errors.username = `用户名请控制在 ${GUEST_FIELD_MAX.username} 字以内。`
  } else if (!username || /\s/.test(usernameRaw) || CONTACT_CONTROL.test(usernameRaw) || CONTACT_INVISIBLE.test(usernameRaw)) {
    errors.username = '用户名含不支持的字符。'
  } else if (reservedUsername(username)) {
    errors.username = '该用户名不可使用。'
  }
  const emailRaw = typeof source.email === 'string' ? source.email.trim() : ''
  const email = cleanText(emailRaw, GUEST_FIELD_MAX.email)
  if (!emailRaw) errors.email = '请填写邮箱。'
  else if (emailRaw.length > GUEST_FIELD_MAX.email) {
    errors.email = `邮箱请控制在 ${GUEST_FIELD_MAX.email} 个字符以内。`
  } else if (
    !email ||
    CONTACT_CONTROL.test(emailRaw) ||
    CONTACT_INVISIBLE.test(emailRaw) ||
    /\s/.test(emailRaw) ||
    !EMAIL_SHAPE.test(emailRaw)
  ) {
    errors.email = '请填写有效的邮箱地址。'
  } else if (emailRaw.slice(0, emailRaw.lastIndexOf('@')).length > EMAIL_LOCAL_MAX) {
    errors.email = '邮箱账号部分过长。'
  }
  const ok = Object.keys(errors).length === 0
  const data = { username, email }
  const firstKey = Object.keys(errors)[0] || ''
  return { ok, errors, data, message: firstKey ? errors[firstKey] : '' }
}

export function validatePublicMessage(raw) {
  const source = raw && typeof raw === 'object' && !Array.isArray(raw) ? raw : {}
  const contact = validateGuestContact(source)
  const errors = {}
  if (contact.errors.username) errors.username = contact.errors.username
  if (contact.errors.email) errors.email = contact.errors.email
  const bodyRaw = typeof source.body === 'string' ? source.body.replace(/\r\n?/g, '\n').trim() : ''
  if (!bodyRaw) errors.body = '请填写留言内容。'
  else if (bodyRaw.length > PUBLIC_FIELD_MAX.publicBody) {
    errors.body = `留言内容请控制在 ${PUBLIC_FIELD_MAX.publicBody} 字以内。`
  }
  const sourceRaw = typeof source.source === 'string' ? source.source.trim() : ''
  if (sourceRaw.length > PUBLIC_FIELD_MAX.publicSource) {
    errors.source = `来源信息请控制在 ${PUBLIC_FIELD_MAX.publicSource} 字以内。`
  }
  const sourceUrlRaw = typeof source.sourceUrl === 'string' ? source.sourceUrl.trim() : ''
  if (sourceUrlRaw.length > PUBLIC_FIELD_MAX.publicSourceUrl) {
    errors.sourceUrl = `来源链接请控制在 ${PUBLIC_FIELD_MAX.publicSourceUrl} 个字符以内。`
  }
  const ok = Object.keys(errors).length === 0
  const data = {
    username: contact.data.username,
    email: contact.data.email,
    body: cleanText(bodyRaw, PUBLIC_FIELD_MAX.publicBody, { multiline: true }),
    source: cleanText(sourceRaw, PUBLIC_FIELD_MAX.publicSource)
  }
  if (sourceUrlRaw) data.sourceUrl = cleanText(sourceUrlRaw, PUBLIC_FIELD_MAX.publicSourceUrl)
  const firstKey = Object.keys(errors)[0] || ''
  return { ok, errors, data, message: firstKey ? errors[firstKey] : '' }
}

export function createEmptyPublicFields() {
  return {
    publicBody: '',
    publicAuthor: '',
    publicTime: '',
    publicSource: ''
  }
}

/**
 * 公开内容校验：仅在主动勾选公开时要求公开正文；其余公开字段选填。
 * 公开字段只包含可公开展示的数据，不包含联系方式、审核理由或附件。
 */
export function validatePublicFields(raw, release = false) {
  const source = raw && typeof raw === 'object' && !Array.isArray(raw) ? raw : {}
  const errors = {}
  const enabled = release === true
  const bodyRaw = typeof source.publicBody === 'string'
    ? source.publicBody.replace(/\r\n?/g, '\n').trim()
    : ''
  const authorRaw = typeof source.publicAuthor === 'string' ? source.publicAuthor.trim() : ''
  const timeRaw = typeof source.publicTime === 'string' ? source.publicTime.trim() : ''
  const sourceRaw = typeof source.publicSource === 'string' ? source.publicSource.trim() : ''

  if (enabled) {
    if (!bodyRaw) errors.publicBody = '请填写公开正文。'
    else if (bodyRaw.length > PUBLIC_FIELD_MAX.publicBody) {
      errors.publicBody = `公开正文请控制在 ${PUBLIC_FIELD_MAX.publicBody} 字以内。`
    }
    if (authorRaw.length > PUBLIC_FIELD_MAX.publicAuthor) {
      errors.publicAuthor = `公开署名请控制在 ${PUBLIC_FIELD_MAX.publicAuthor} 字以内。`
    }
    if (timeRaw.length > PUBLIC_FIELD_MAX.publicTime) {
      errors.publicTime = `公开时间请控制在 ${PUBLIC_FIELD_MAX.publicTime} 字以内。`
    }
    if (sourceRaw.length > PUBLIC_FIELD_MAX.publicSource) {
      errors.publicSource = `公开来源信息请控制在 ${PUBLIC_FIELD_MAX.publicSource} 字以内。`
    }
  }

  const ok = Object.keys(errors).length === 0
  const data = {
    publicBody: cleanText(bodyRaw, PUBLIC_FIELD_MAX.publicBody, { multiline: true }),
    publicAuthor: cleanText(authorRaw, PUBLIC_FIELD_MAX.publicAuthor),
    publicTime: cleanText(timeRaw, PUBLIC_FIELD_MAX.publicTime),
    publicSource: cleanText(sourceRaw, PUBLIC_FIELD_MAX.publicSource)
  }
  const firstKey = Object.keys(errors)[0] || ''
  return { ok, errors, data, release: enabled, message: firstKey ? errors[firstKey] : '' }
}

/**
 * 构造 multipart 请求体；空的选填字段不发送。
 * 联系方式作为顶层 username / email 字段随私密线索提交，绝不写入草稿或公开字段。
 */
export function buildFormData(data, file, publicFields = null, contact = null) {
  const source = data && typeof data === 'object' && !Array.isArray(data) ? data : {}
  const form = new FormData()
  form.append('description', cleanText(source.description, FIELD_MAX.description, { multiline: true }))
  const contactData = contact && typeof contact === 'object' && !Array.isArray(contact) ? contact : {}
  const username = cleanText(contactData.username, GUEST_FIELD_MAX.username)
  const email = cleanText(contactData.email, GUEST_FIELD_MAX.email)
  if (username) form.append('username', username)
  if (email) form.append('email', email)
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
  const publicSource = publicFields && typeof publicFields === 'object' && !Array.isArray(publicFields)
    ? publicFields
    : null
  if (publicSource && publicSource.release === true) {
    form.append('publicRelease', '1')
    const publicValues = {
      publicBody: cleanText(publicSource.publicBody, PUBLIC_FIELD_MAX.publicBody, { multiline: true }),
      publicAuthor: cleanText(publicSource.publicAuthor, PUBLIC_FIELD_MAX.publicAuthor),
      publicTime: cleanText(publicSource.publicTime, PUBLIC_FIELD_MAX.publicTime),
      publicSource: cleanText(publicSource.publicSource, PUBLIC_FIELD_MAX.publicSource)
    }
    for (const key of ['publicBody', 'publicAuthor', 'publicTime', 'publicSource']) {
      if (publicValues[key]) form.append(key, publicValues[key])
    }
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

/**
 * 公开投影白名单归一化：只保留公开来源键、公开正文、署名、时间、来源信息
 * 与父回复键；原帖来源 URL 不进入公开前端模型（也不透传任何内部字段/附件）。
 */
export function normalizePublicClue(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const sourceKey = cleanText(raw.sourceKey, PUBLIC_FIELD_MAX.sourceKey)
  const body = cleanText(raw.body, PUBLIC_FIELD_MAX.publicBody, { multiline: true })
  if (!sourceKey || !body) return null
  return {
    sourceKey,
    body,
    author: cleanText(raw.author, PUBLIC_FIELD_MAX.publicAuthor),
    time: cleanText(raw.time, PUBLIC_FIELD_MAX.publicTime),
    source: cleanText(raw.source, PUBLIC_FIELD_MAX.publicSource),
    parentSourceKey: cleanText(raw.parentSourceKey, PUBLIC_FIELD_MAX.parentSourceKey)
  }
}

/** GET /api/clues/public 的 {items,nextOffset} 列表归一化；格式不对返回 null。 */
export function normalizePublicClueList(data) {
  if (!data || typeof data !== 'object' || Array.isArray(data) || !Array.isArray(data.items)) return null
  const items = data.items.map(normalizePublicClue).filter(Boolean)
  const rawNext = data.nextOffset
  let nextOffset = null
  if (rawNext !== null && rawNext !== undefined) {
    if (!Number.isSafeInteger(rawNext) || rawNext < 0) return null
    nextOffset = rawNext
  }
  return { items, nextOffset }
}

/** 清理服务端错误文本，避免换行、控制字符或超长内容破坏页面。 */
export function sanitizeErrorText(value, fallback = '操作未完成，请稍后重试。') {
  const text = cleanText(value, 300)
  return text || fallback
}
