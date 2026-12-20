/*
 * 管理员发布后台的纯状态/展示辅助（无 DOM、无存储、无 console）。
 * 状态与发布核验都来自服务端真实 worker 校验结果；这里只做分组、文案和按钮可用性判定，
 * 不自行拼接命令、不自行认定发布成功。
 */

export const STATUS_META = Object.freeze({
  saved: { label: '已保存', tone: 'pending', hint: '已保存，等待校验/审核；未影响正式数据。' },
  pending: { label: '待审', tone: 'pending', hint: '已入库待审，未批准前不影响原数据。' },
  failed: { label: '发布失败', tone: 'rejected', hint: '本地发布失败，未改有效版；可核对失败原因后重试。' },
  approved_pending_publish: {
    label: '已批准 · 待发布',
    tone: 'approved',
    hint: '已批准但尚未完成发布验收；需复制命令在本地校验并同步 Cloudflare。'
  },
  published: { label: '历史发布验收', tone: 'accepted', hint: '服务端可信读回核验通过；这里仅展示该次发布的历史验收记录，不代表当前有效版本。' },
  rejected: { label: '已拒绝', tone: 'rejected', hint: '已拒绝；不影响原数据。' },
  unknown: { label: '未知状态', tone: 'unknown', hint: '无法识别当前状态，暂不能操作；请刷新确认。' }
})

export const FILTER_TABS = Object.freeze([
  { value: 'all', label: '全部' },
  { value: 'pending', label: '待处理' },
  { value: 'approved_pending_publish', label: '待发布' },
  { value: 'published', label: '历史发布' },
  { value: 'failed', label: '失败' },
  { value: 'rejected', label: '已拒绝' }
])

export function statusMeta(status) {
  return STATUS_META[status] || STATUS_META.unknown
}

export function groupForStatus(status) {
  if (status === 'pending' || status === 'saved') return 'pending'
  if (status === 'approved_pending_publish' || status === 'published' || status === 'failed' || status === 'rejected') {
    return status
  }
  return 'unknown'
}

export function filterItems(items, tab) {
  const list = Array.isArray(items) ? items : []
  if (!tab || tab === 'all') return list
  return list.filter(item => groupForStatus(item.status) === tab)
}

export function countForTab(items, tab) {
  return filterItems(items, tab).length
}

export function statusLabel(item) {
  if (!item) return '未知状态'
  if (item.status === 'published') {
    if (item.verification?.ok === true) return '历史发布验收'
    if (item.verification?.ok === false) return '核验未通过'
    return '待核验'
  }
  return statusMeta(item.status).label
}

export function statusTone(item) {
  if (!item) return 'unknown'
  if (item.status === 'published') {
    if (item.verification?.ok === true) return 'published'
    if (item.verification?.ok === false) return 'rejected'
    return 'pending'
  }
  return item.status
}

export function statusHint(item) {
  if (!item) return ''
  if (item.status === 'published' && item.verification?.ok !== true) {
    return '服务端尚未返回可信读回核验通过结果；暂不能作为历史发布验收记录。'
  }
  return statusMeta(item.status).hint
}

export function validationLabel(item) {
  const ok = item?.validation?.ok
  if (ok === true) return '校验通过'
  if (ok === false) return '检查失败'
  return '未返回失败记录'
}

export function validationTone(item) {
  const ok = item?.validation?.ok
  if (ok === true) return 'ok'
  if (ok === false) return 'failed'
  return 'unknown'
}

export function hasReviewDetail(item) {
  const detail = item?.reviewDetail
  if (!detail || typeof detail !== 'object') return false
  return Boolean(detail.hasChange && (detail.oldValue || detail.newValue) && detail.reason && detail.source)
}

export function approveBlockReason(item) {
  if (!item) return '未选择提案。'
  if (item.status !== 'pending') return '当前状态不能同意；请刷新最新状态后再试。'
  if (item.version === null) return '缺少版本号，请刷新后重试。'
  if (item.validation && item.validation.ok === false) {
    return '服务端校验未通过，暂不能同意。'
  }
  const detail = item.reviewDetail
  if (!detail || !detail.hasChange || (!detail.oldValue && !detail.newValue)) {
    return '修改前后值待接：当前 owner-only 接口尚未返回具体修改前/后值，放行前需核对后再同意。'
  }
  if (!detail.reason) {
    return '审核依据（reason）待接：当前 owner-only 接口尚未返回审核依据，放行前需核对依据后再同意。'
  }
  if (!detail.source) {
    return '出处（source）待接：当前 owner-only 接口尚未返回出处，放行前需核对来源后再同意。'
  }
  return ''
}

export function canApprove(item) {
  return approveBlockReason(item) === ''
}

export function canReject(item) {
  return Boolean(item && item.status === 'pending' && item.version !== null)
}

export function canRetry(item) {
  return Boolean(item && item.status === 'failed' && item.version !== null)
}

export function canCopyCommand(item) {
  return Boolean(
    item &&
    item.status === 'approved_pending_publish' &&
    item.command &&
    typeof item.command.text === 'string' &&
    item.command.text
  )
}

export function canIssueCredential(item) {
  return Boolean(
    item &&
    item.status === 'approved_pending_publish' &&
    item.version !== null &&
    item.idText
  )
}

export function commandTextOf(item) {
  const text = item?.command?.text
  return typeof text === 'string' ? text : ''
}

export function isEffective(item) {
  return Boolean(item && item.status === 'published' && item.verification?.ok === true)
}

export function verificationLabel(item) {
  const verification = item?.verification
  if (!verification) return '尚未核验'
  if (verification.ok === true) return '服务端可信读回核验通过'
  if (verification.ok === false) return '服务端核验未通过'
  return '服务端核验结果未判定'
}

export function failureText(item) {
  if (!item || item.status !== 'failed') return ''
  const message = item.verification?.message || item.validation?.message || ''
  if (message) return message
  return '本地发布失败，未改有效版'
}

export function reviewTargets(item) {
  const targets = item?.reviewDetail?.targets
  return Array.isArray(targets) ? targets : []
}

export function hasSameVersionProof(item) {
  const proof = item?.verification
  if (!proof || proof.ok !== true) return false
  return Boolean(
    proof.generation !== null &&
    proof.activeVersion &&
    proof.rootVersion &&
    proof.searchRowHash &&
    proof.exportDigestSha256 &&
    proof.updateManifestSha256 &&
    proof.publicationBinding?.parentVersion &&
    proof.publicationBinding?.scopeKey &&
    proof.publicationBinding?.patchCollectionSha256 &&
    Array.isArray(proof.features) &&
    proof.features.length > 0
  )
}

export function effectiveText(item) {
  if (!item) return ''
  if (isEffective(item)) return '历史发布验收通过：服务端可信读回核验确认该次发布时目标与预期数据一致；仅作历史记录，不代表当前有效版本；当前有效版本需实际读取公开 current/meta 确认。'
  if (item.status === 'published') return '服务端状态为 published，但缺少可信读回核验通过结果；暂不能作为历史发布验收记录。'
  if (item.status === 'approved_pending_publish') {
    return '尚未完成发布验收：批准只生成受约束命令与待发布任务；需下载短期凭据、复制固定命令在本地校验并同步 Cloudflare，再刷新查看服务端核验结果。'
  }
  if (item.status === 'pending') return '尚未批准：不影响原数据与公开读取。'
  if (item.status === 'failed') return '发布失败（failed）：正式数据未变，未写入有效版；可重试发布，重试后旧命令与旧凭据失效，需重新生成短期凭据。'
  if (item.status === 'rejected') return '已拒绝：不影响原数据与公开读取。'
  return '未知状态：仅展示，不提供操作。'
}

export function itemSummary(item) {
  if (!item) return ''
  const bits = []
  if (item.year) bits.push(`${item.year} 年`)
  if (item.level) bits.push(item.level)
  if (item.province) bits.push(item.province)
  if (item.title) bits.push(item.title)
  else if (item.summary) bits.push(item.summary)
  return bits.join(' · ') || '未提供摘要'
}

export function versionText(item) {
  return item && item.version !== null ? `版本 ${item.version}` : '版本未提供'
}
