/*
 * 私密线索草稿：仅使用当前标签页的 sessionStorage，按地图场景隔离。
 *
 * - 只保存线索文本与地图关联字段（白名单），绝不接受用户名、邮箱等联系信息，
 *   也不保存附件内容或文件名。
 * - 不依赖账号、会话或登录身份；所有访客共用同一「地图场景」草稿键。
 * - 不接触持久化浏览器存储；存储异常或配额不足时不阻断填写与提交。
 */

import { FORM_FIELDS, cleanText, normalizeLevel, normalizeYear, sanitizeFields } from './contract.js'

export const DRAFT_PREFIX = 'ctamap.clues.draft.v3'
const DRAFT_VERSION = 3

function defaultStorage() {
  try {
    if (typeof window !== 'undefined' && window.sessionStorage) return window.sessionStorage
  } catch {
    /* 浏览器禁用存储时忽略 */
  }
  return null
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

/** 草稿键只含地图场景，不含任何账号或联系信息。 */
export function draftStorageKey(mapContext) {
  return `${DRAFT_PREFIX}:${mapSceneKey(mapContext)}`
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

/** 读取当前地图场景的文本草稿；永远不会恢复任何联系方式。 */
export function loadDraft(mapContext, storage = defaultStorage()) {
  const key = draftStorageKey(mapContext)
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

/** 保存线索文本草稿：白名单字段只有 FORM_FIELDS，任何联系信息都会被丢弃。 */
export function saveDraft(mapContext, fields, storage = defaultStorage()) {
  const key = draftStorageKey(mapContext)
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

export function clearDraft(mapContext, storage = defaultStorage()) {
  const key = draftStorageKey(mapContext)
  if (!key || !storage || typeof storage.removeItem !== 'function') return false
  try {
    storage.removeItem(key)
    return true
  } catch {
    return false
  }
}
