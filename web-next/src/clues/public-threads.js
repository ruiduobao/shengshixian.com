/*
 * 公开留言线程分组与分页合并。
 * 后端 threads=1 按顶层留言分页并同页返回全部后代；前端只按 parentSourceKey
 * 建树，保持任意深度嵌套；缺失父项的数据也会作为根显示，避免静默丢失。
 */

/** Refresh failure status: preserve old list when any item is already loaded. */
export function publicLoadFailureStatus(hasOldItems) {
  return hasOldItems ? 'ready' : 'error'
}

/** True when the new posted top-level message appears on the first screen (any root position; UTC order already applied). */
export function isPostedMessageAtTop(items, postedSourceKey) {
  if (!postedSourceKey || !Array.isArray(items) || !items.length) return false
  return items.some(item => item && item.sourceKey === postedSourceKey && !item.parentSourceKey)
}

export function mergePublicItems(existing, incoming) {
  const merged = []
  const seen = new Set()
  for (const item of [
    ...(Array.isArray(existing) ? existing : []),
    ...(Array.isArray(incoming) ? incoming : [])
  ]) {
    if (!item || typeof item !== 'object' || typeof item.sourceKey !== 'string' || !item.sourceKey) continue
    if (seen.has(item.sourceKey)) continue
    seen.add(item.sourceKey)
    merged.push(item)
  }
  return merged
}

function publicTimeText(node) {
  return typeof node?.time === 'string' ? node.time.trim() : ''
}

/** Time descending; equal times keep the input order (stable tie-break). */
function comparePublicTimeDesc(a, b) {
  const timeA = publicTimeText(a)
  const timeB = publicTimeText(b)
  if (timeA === timeB) return 0
  return timeA < timeB ? 1 : -1
}

export function buildPublicThreadForest(items) {
  const byKey = new Map()
  const nodes = []
  for (const raw of Array.isArray(items) ? items : []) {
    if (!raw || typeof raw !== 'object' || typeof raw.sourceKey !== 'string' || !raw.sourceKey) continue
    if (byKey.has(raw.sourceKey)) continue
    const node = { ...raw, depth: 0, replyCount: 0, replies: [] }
    byKey.set(raw.sourceKey, node)
    nodes.push(node)
  }
  const childrenByParent = new Map()
  const roots = []
  for (const node of nodes) {
    const parentKey = typeof node.parentSourceKey === 'string' ? node.parentSourceKey : ''
    if (parentKey && parentKey !== node.sourceKey && byKey.has(parentKey)) {
      if (!childrenByParent.has(parentKey)) childrenByParent.set(parentKey, [])
      childrenByParent.get(parentKey).push(node)
    } else {
      roots.push(node)
    }
  }
  for (const children of childrenByParent.values()) children.sort(comparePublicTimeDesc)
  roots.sort(comparePublicTimeDesc)
  const visited = new Set()
  function attach(node, depth) {
    if (visited.has(node.sourceKey)) return null
    visited.add(node.sourceKey)
    const replies = []
    let replyCount = 0
    for (const child of childrenByParent.get(node.sourceKey) || []) {
      const built = attach(child, depth + 1)
      if (built) {
        replies.push(built)
        replyCount += 1 + built.replyCount
      }
    }
    return { ...node, depth, replyCount, replies }
  }
  const forest = []
  for (const root of roots) {
    const built = attach(root, 0)
    if (built) forest.push(built)
  }
  // Defensive: break cycles / surface unreachable nodes as roots instead of hiding them.
  for (const node of nodes) {
    if (visited.has(node.sourceKey)) continue
    const built = attach(node, 0)
    if (built) forest.push(built)
  }
  return forest
}

/** 公开留言时间：保留原始 ISO 作为 <time datetime>，展示为本地化中文年月日时分。 */
export function publicTimeDisplay(node) {
  const raw = typeof node?.time === 'string' ? node.time.trim() : ''
  if (!raw) return { datetime: '', text: '' }
  const parsed = new Date(raw)
  const valid = !Number.isNaN(parsed.getTime())
  const pad = value => String(value).padStart(2, '0')
  const text = valid
    ? `${parsed.getFullYear()}年${parsed.getMonth() + 1}月${parsed.getDate()}日 ${pad(parsed.getHours())}:${pad(parsed.getMinutes())}`
    : raw
  return { datetime: valid ? raw : '', text }
}
