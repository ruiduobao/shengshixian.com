/*
 * 线索草稿：仅使用当前标签页的 sessionStorage，按「登录身份 + 地图场景」隔离。
 *
 * - 只使用会话存储，不接触持久化浏览器存储，不保存任何附件内容或文件名。
 * - 未确认登录（user 无有效 id）时拒绝读取和写入草稿。
 * - 存储键包含身份与地图场景的哈希，A 账号退出后 B 账号不会读到 A 的草稿。
 * - 所有存储访问都容错，隐私模式或配额不足时不阻断填写与提交。
 */

import { FORM_FIELDS, cleanText, normalizeLevel, normalizeYear, sanitizeFields } from './contract.js'

export const DRAFT_PREFIX = 'ctamap.clues.draft.v2'
const DRAFT_VERSION = 2

function defaultStorage() {
  try {
    if (typeof window !== 'undefined' && window.sessionStorage) return window.sessionStorage
  } catch {
    /* 浏览器禁用存储时忽略 */
  }
  return null
}

function validUserId(user) {
  if (!user || typeof user !== 'object' || Array.isArray(user)) return ''
  const raw = user.id
  if (typeof raw !== 'string' && typeof raw !== 'number') return ''
  return cleanText(raw, 160)
}

function stableHash(text) {
  const input = String(text || '')
  let first = 0x811c9dc5
  let second = 0x9e3779b9
  for (let index = 0; index < input.length; index += 1) {
    const code = input.charCodeAt(index)
    first = Math.imul(first ^ code, 0x01000193) >>> 0
    second = Math.imul(second ^ (code + index + 1), 0x85ebca6b) >>> 0
  }
  return `${first.toString(16).padStart(8, '0')}${second.toString(16).padStart(8, '0')}`
}

export function identityKey(user) {
  const id = validUserId(user)
  return id ? `u-${stableHash(id)}` : ''
}

function mapSceneValues(mapContext) {
  const ctx = mapContext && typeof mapContext === 'object' && !Array.isArray(mapContext) ? mapContext : {}
  const provinceRaw = cleanText(ctx.province, 64)
  const province = provinceRaw.toLowerCase() === 'all' ? '' : provinceRaw
  return [
    normalizeYear(ctx.year),
    normalizeLevel(ctx.level),
    province,
    cleanText(ctx.featureId, 160),
    cleanText(ctx.name, 200)
  ]
}

export function mapSceneKey(mapContext) {
  const values = mapSceneValues(mapContext)
  if (!values.some(Boolean)) return 'general'
  return `map-${stableHash(JSON.stringify(values))}`
}

/** 草稿键：未确认登录身份时返回空串，调用方不得访问存储。 */
export function draftStorageKey(user, mapContext) {
  const identity = identityKey(user)
  if (!identity) return ''
  return `${DRAFT_PREFIX}:${identity}:${mapSceneKey(mapContext)}`
}

export function hasDraftContent(fields) {
  const source = fields && typeof fields === 'object' ? fields : {}
  return FORM_FIELDS.some(key => Boolean(cleanText(source[key], 0, key === 'description' ? { multiline: true } : undefined)))
}

function normalizeDraft(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  if (raw.version !== DRAFT_VERSION) return null
  return sanitizeFields(raw)
}

/** 仅在确认登录后调用：读取当前身份与地图场景对应的草稿。 */
export function loadDraft(user, mapContext, storage = defaultStorage()) {
  const key = draftStorageKey(user, mapContext)
  if (!key || !storage || typeof storage.getItem !== 'function') return null
  try {
    const text = storage.getItem(key)
    if (!text || typeof text !== 'string') return null
    const data = JSON.parse(text)
    const fields = normalizeDraft(data)
    if (!fields || !hasDraftContent(fields)) return null
    return fields
  } catch {
    return null
  }
}

/** 仅在确认登录后调用：保存表单文本，不保存附件或任何未知字段。 */
export function saveDraft(user, mapContext, fields, storage = defaultStorage()) {
  const key = draftStorageKey(user, mapContext)
  if (!key || !storage) return false
  try {
    if (!hasDraftContent(fields)) {
      if (typeof storage.removeItem === 'function') storage.removeItem(key)
      return true
    }
    if (typeof storage.setItem !== 'function') return false
    const data = { version: DRAFT_VERSION, ...sanitizeFields(fields) }
    storage.setItem(key, JSON.stringify(data))
    return true
  } catch {
    return false
  }
}

export function clearDraft(user, mapContext, storage = defaultStorage()) {
  const key = draftStorageKey(user, mapContext)
  if (!key || !storage || typeof storage.removeItem !== 'function') return false
  try {
    storage.removeItem(key)
    return true
  } catch {
    return false
  }
}

function storageKeys(storage) {
  const keys = []
  if (!storage) return keys
  try {
    const length = Number(storage.length)
    if (Number.isInteger(length) && length > 0 && typeof storage.key === 'function') {
      for (let index = 0; index < length; index += 1) {
        const key = storage.key(index)
        if (typeof key === 'string') keys.push(key)
      }
    }
  } catch {
    return []
  }
  return keys
}

function removeKeys(storage, keys) {
  if (!storage || typeof storage.removeItem !== 'function') return 0
  let removed = 0
  for (const key of keys) {
    try {
      storage.removeItem(key)
      removed += 1
    } catch {
      /* 单条失败不影响其余清理 */
    }
  }
  return removed
}

/** 退出登录或确认未登录时：清除当前标签页内所有线索草稿。 */
export function forgetAllDrafts(storage = defaultStorage()) {
  const keys = storageKeys(storage).filter(key => key.startsWith(`${DRAFT_PREFIX}:`))
  return removeKeys(storage, keys)
}

/** 确认登录身份后：移除其他账号的草稿，只保留当前账号的隔离草稿。 */
export function pruneOtherUserDrafts(user, storage = defaultStorage()) {
  const identity = identityKey(user)
  if (!identity) return 0
  const ownPrefix = `${DRAFT_PREFIX}:${identity}:`
  const keys = storageKeys(storage).filter(key => key.startsWith(`${DRAFT_PREFIX}:`) && !key.startsWith(ownPrefix))
  return removeKeys(storage, keys)
}

/** 跨账号切换时清除指定账号的所有场景草稿。 */
export function forgetUserDrafts(user, storage = defaultStorage()) {
  const identity = identityKey(user)
  if (!identity) return 0
  const prefix = `${DRAFT_PREFIX}:${identity}:`
  const keys = storageKeys(storage).filter(key => key.startsWith(prefix))
  return removeKeys(storage, keys)
}
