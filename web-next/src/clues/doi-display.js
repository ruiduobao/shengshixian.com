/*
 * 公开留言正文中的唯一已核定历史 DOI 安全链接化。
 *
 * 只识别 2026-12-05T04:16:01Z 历史回复经核定的精确记录 DOI
 * 10.5281/zenodo.22179207（非 concept DOI）。其它任意 URL、协议、
 * 相邻/嵌入的恶意链接一律保持纯文本，由 Vue 文本插值转义显示。
 * 不携带 sourceKey 映射，不改变作者与时间，也不生成 HTML 字符串。
 */

export const APPROVED_HISTORICAL_DOI = '10.5281/zenodo.22179207'
export const APPROVED_HISTORICAL_DOI_URL = `https://doi.org/${APPROVED_HISTORICAL_DOI}`

const BLOCKED_BOUNDARY = /[A-Za-z0-9._~:/?#\[\]@!$&'*+,;=%-]/

function boundaryOk(text, start, end) {
  const before = start > 0 ? text[start - 1] : ''
  const after = end < text.length ? text[end] : ''
  if (before && BLOCKED_BOUNDARY.test(before)) return false
  if (after && BLOCKED_BOUNDARY.test(after)) return false
  return true
}

/**
 * 将公开正文拆分展示片段：[{type:'text', text}, {type:'link', href, label}]。
 * href 永远是固定安全的 doi.org 地址；label 保持原文匹配到的精确文本。
 */
export function splitApprovedHistoricalDoi(body) {
  if (typeof body !== 'string' || !body) return [{ type: 'text', text: '' }]
  const targets = [
    { needle: APPROVED_HISTORICAL_DOI_URL, label: APPROVED_HISTORICAL_DOI_URL },
    { needle: APPROVED_HISTORICAL_DOI, label: APPROVED_HISTORICAL_DOI }
  ]
  const segments = []
  let pos = 0
  while (pos < body.length) {
    let bestIndex = -1
    let best = null
    for (const target of targets) {
      let from = pos
      while (from < body.length) {
        const index = body.indexOf(target.needle, from)
        if (index < 0) break
        if (boundaryOk(body, index, index + target.needle.length)) {
          if (bestIndex < 0 || index < bestIndex) {
            bestIndex = index
            best = target
          }
          break
        }
        from = index + 1
      }
    }
    if (bestIndex < 0) break
    if (bestIndex > pos) {
      segments.push({ type: 'text', text: body.slice(pos, bestIndex) })
    }
    segments.push({
      type: 'link',
      href: APPROVED_HISTORICAL_DOI_URL,
      label: best.label
    })
    pos = bestIndex + best.needle.length
  }
  if (pos < body.length) {
    segments.push({ type: 'text', text: body.slice(pos) })
  }
  if (!segments.length) {
    segments.push({ type: 'text', text: body })
  }
  return segments
}
