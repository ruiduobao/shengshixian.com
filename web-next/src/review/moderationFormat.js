/*
 * 审核台（/review/）纯展示辅助：状态文案、敏感信息脱敏、修改前后文本对照。
 *
 * 约束：
 * - 全部输出均为纯文本/数字，交给 Vue 插值转义；本模块不拼装 HTML、不生成链接。
 * - 不读取 DOM、不写存储、不打印日志；可在 Node 单元测试中直接调用。
 * - 只保留审核需要的字段；联系方式一律走 maskEmail 脱敏后再展示。
 */

export const CONTRIBUTION_STATUS_META = Object.freeze({
  pending: { label: '待审', tone: 'warning', hint: '等待管理员处理；未通过前不影响任何公开数据。' },
  advised: { label: '机器已建议', tone: 'info', hint: '已有机器意见待人工确认；仍需管理员决定。' },
  approved: { label: '已批准', tone: 'success', hint: '人工已通过；通过不等于发布，仍需受控发布流程。' },
  rejected: { label: '已驳回', tone: 'danger', hint: '人工已驳回；不影响原数据，可保留原因备查。' },
  unknown: { label: '状态未知', tone: 'neutral', hint: '无法识别当前状态，请刷新确认后再操作。' }
})

export const DECISION_META = Object.freeze({
  approve: { label: '通过', tone: 'success' },
  reject: { label: '驳回', tone: 'danger' },
  revert: { label: '撤回', tone: 'warning' }
})

export const ADVICE_META = Object.freeze({
  support: { label: '建议通过', tone: 'success' },
  approve: { label: '建议通过', tone: 'success' },
  accept: { label: '建议通过', tone: 'success' },
  oppose: { label: '建议驳回', tone: 'danger' },
  reject: { label: '建议驳回', tone: 'danger' },
  insufficient: { label: '材料不足', tone: 'warning' },
  flag: { label: '需人工核对', tone: 'warning' },
  hold: { label: '暂缓', tone: 'warning' },
  query: { label: '需补充材料', tone: 'info' }
})

export const MAIL_STATUS_META = Object.freeze({
  sent: { label: '邮件已发送', tone: 'success' },
  pending: { label: '邮件待发送', tone: 'warning' },
  sending: { label: '邮件发送中', tone: 'warning' },
  retryable: { label: '邮件将重试', tone: 'warning' },
  unknown: { label: '发送结果未知', tone: 'danger' },
  failed: { label: '邮件发送失败', tone: 'danger' },
  none: { label: '无邮件记录', tone: 'neutral' }
})

const KIND_LABELS = {
  attribute: '属性提案',
  geometry: '几何提案',
  topology: '拓扑提案',
  message: '留言类',
  clue: '线索',
  note: '备注提案'
}

const LEVEL_LABELS = {
  province: '省级',
  provincial: '省级',
  prefecture: '地级',
  city: '地级',
  county: '县级',
  district: '县级',
  town: '乡级',
  township: '乡级'
}

const FIELD_LABELS = {
  name: '名称',
  code: '区划代码',
  adcode: '区划代码',
  note: '备注',
  remark: '备注',
  geometry: '几何',
  geom: '几何',
  shape: '几何',
  level: '行政级别',
  parent: '上级区划',
  parentid: '上级区划',
  area: '面积',
  population: '人口'
}

export function clipPlain(value, max = 240) {
  if (value === null || value === undefined) return ''
  const text = typeof value === 'string' ? value : String(value)
  const clean = text.replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F]/g, ' ').trim()
  if (clean.length <= max) return clean
  return `${clean.slice(0, max)}…`
}

export function contributionStatus(status) {
  const key = typeof status === 'string' ? status.trim().toLowerCase() : ''
  return Object.hasOwn(CONTRIBUTION_STATUS_META, key) ? key : 'unknown'
}

export function contributionStatusLabel(status) {
  return CONTRIBUTION_STATUS_META[contributionStatus(status)].label
}

export function contributionStatusTone(status) {
  return CONTRIBUTION_STATUS_META[contributionStatus(status)].tone
}

export function contributionStatusHint(status) {
  return CONTRIBUTION_STATUS_META[contributionStatus(status)].hint
}

export function decisionLabel(decision) {
  const key = typeof decision === 'string' ? decision.trim().toLowerCase() : ''
  return Object.hasOwn(DECISION_META, key) ? DECISION_META[key].label : (clipPlain(decision, 20) || '已记录')
}

export function decisionTone(decision) {
  const key = typeof decision === 'string' ? decision.trim().toLowerCase() : ''
  return Object.hasOwn(DECISION_META, key) ? DECISION_META[key].tone : 'neutral'
}

export function adviceLabel(advice) {
  const key = typeof advice === 'string' ? advice.trim().toLowerCase() : ''
  return Object.hasOwn(ADVICE_META, key) ? ADVICE_META[key].label : (clipPlain(advice, 24) || '机器意见')
}

export function adviceTone(advice) {
  const key = typeof advice === 'string' ? advice.trim().toLowerCase() : ''
  return Object.hasOwn(ADVICE_META, key) ? ADVICE_META[key].tone : 'neutral'
}

export function mailStatusMeta(status) {
  const key = typeof status === 'string' ? status.trim().toLowerCase() : ''
  return Object.hasOwn(MAIL_STATUS_META, key) ? MAIL_STATUS_META[key] : MAIL_STATUS_META.none
}

export function kindLabel(kind) {
  if (kind === null || kind === undefined || kind === '') return '未标注类型'
  const key = String(kind).trim().toLowerCase()
  return KIND_LABELS[key] || clipPlain(kind, 24)
}

export function levelText(level) {
  if (level === null || level === undefined || level === '') return ''
  const key = String(level).trim().toLowerCase()
  return LEVEL_LABELS[key] || clipPlain(level, 16)
}

export function fieldText(field) {
  if (field === null || field === undefined || field === '') return '未标注字段'
  const key = String(field).trim().toLowerCase()
  return FIELD_LABELS[key] || clipPlain(field, 24)
}

export function originLabel(origin) {
  switch (origin.toLowerCase()) {
    case 'editor': return '编辑器提交'
    case 'api': return '接口提交'
    case 'public-intake': return '公开投稿'
    default: return origin ? '其他来源' : '未记录'
  }
}

/** 目标摘要展示区划信息和简短的要素编号，完整编号在详情中查看。 */
export function targetSummary(target) {
  if (!target || typeof target !== 'object') return '未记录目标'
  const parts = []
  if (target.year !== null && target.year !== undefined && target.year !== '') {
    parts.push(`${clipPlain(target.year, 8)} 年`)
  }
  const level = levelText(target.level)
  if (level) parts.push(level)
  if (target.province) parts.push(clipPlain(target.province, 12))
  if (target.featureId) parts.push(`要素 ${clipPlain(target.featureId, 8)}`)
  return parts.length ? parts.join(' · ') : '未记录目标'
}

const BASELINE_KEYS = new Set([
  'baseRef', 'identityRef', 'baseVersion', 'baseSource', 'basePrecision',
  'baseRootVersion', 'baseActiveVersion', 'baseGeoVersion', 'baseAttrVersion', 'source'
])

export function baselineComparison(baseline) {
  const missing = { kind: 'missing', text: '' }
  // 接口对未保存基线的提案返回 null，只有基线内的 oldValue: null 表示原字段为空。
  if (!baseline || baseline.kind === 'null') return { before: missing }
  if (baseline.kind !== 'object' || Array.isArray(baseline.value)) return { before: baseline }

  const raw = baseline.value
  if (!Object.hasOwn(raw, 'oldValue')) {
    const keys = Object.keys(raw)
    if (keys.length && keys.every((key) => BASELINE_KEYS.has(key))) {
      return { before: missing, metadata: raw }
    }
    return { before: baseline }
  }

  const { oldValue, ...metadata } = raw
  let before = missing
  if (oldValue === null) before = { kind: 'null', text: '' }
  else if (typeof oldValue === 'string') {
    before = { kind: oldValue.trim() ? 'text' : 'empty', text: oldValue }
  } else if (typeof oldValue === 'object') before = { kind: 'object', text: '', value: oldValue }
  else if (typeof oldValue === 'number' || typeof oldValue === 'boolean') {
    before = { kind: 'scalar', text: String(oldValue) }
  }
  return { before, metadata: Object.keys(metadata).length ? metadata : null }
}

/** 邮箱脱敏：保留首字符与域名，其余省略。无效或空值返回空串。 */
export function maskEmail(email) {
  if (typeof email !== 'string') return ''
  const value = email.trim()
  const at = value.lastIndexOf('@')
  if (at <= 0 || at === value.length - 1) return ''
  const local = value.slice(0, at)
  const domain = value.slice(at + 1)
  if (!domain.includes('.') || domain.length > 254) return ''
  const head = local.slice(0, 1)
  return `${head}***@${domain}`
}

/** 置信度 0–1 → 百分比文本；也接受 0–100 的整数。 */
export function confidenceText(value) {
  const n = Number(value)
  if (!Number.isFinite(n) || n < 0) return ''
  const pct = n <= 1 ? n * 100 : n
  if (pct > 100) return ''
  const rounded = Math.round(pct)
  return `${rounded}%`
}

export function formatCount(value) {
  const n = Number(value)
  if (!Number.isFinite(n) || n < 0) return ''
  try {
    return n.toLocaleString('zh-CN')
  } catch {
    return String(Math.floor(n))
  }
}

/**
 * 修改前后的纯文本差异分段（仅用于短文本，长文本返回 null）。
 * 做法：裁掉公共前缀与公共后缀，把中间剩余部分标为变化区间。
 * 这不是精确的词级 diff，但足以让审核人一眼看到改动位置，且是纯文本。
 */
export function buildTextDiff(before, after, maxChars = 600) {
  if (typeof before !== 'string' || typeof after !== 'string') return null
  if (!before || !after) return null
  if (before.length > maxChars || after.length > maxChars) return null
  if (before === after) return null

  const minLength = Math.min(before.length, after.length)
  let prefix = 0
  while (prefix < minLength && before[prefix] === after[prefix]) prefix += 1
  let suffix = 0
  while (
    suffix < minLength - prefix &&
    before[before.length - 1 - suffix] === after[after.length - 1 - suffix]
  ) {
    suffix += 1
  }

  const beforeHead = before.slice(0, prefix)
  const beforeMid = before.slice(prefix, before.length - suffix)
  const afterHead = after.slice(0, prefix)
  const afterMid = after.slice(prefix, after.length - suffix)
  const tail = before.slice(before.length - suffix)

  const wrap = (head, mid) => {
    const segments = []
    if (head) segments.push({ text: head, changed: false })
    if (mid) segments.push({ text: mid, changed: true })
    if (tail) segments.push({ text: tail, changed: false })
    return segments
  }
  return {
    before: wrap(beforeHead, beforeMid),
    after: wrap(afterHead, afterMid)
  }
}

/** 时间线排序键：毫秒时间戳，非法时间按 0（排最前/最旧）。 */
export function timeValue(value) {
  if (value === null || value === undefined || value === '') return 0
  const stamp = Date.parse(typeof value === 'number' ? new Date(value).toISOString() : String(value))
  return Number.isFinite(stamp) ? stamp : 0
}
