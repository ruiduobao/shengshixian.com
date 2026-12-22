import { reactive } from 'vue'
import { AuthApiError, fetchAuthSession, logout as apiLogout } from './api.js'
import { clearSessionFetchCache } from '../shared/sessionFetch.js'

/*
 * 全站账户会话状态。只在内存中保存当前用户与登录方式配置；
 * 退出时清理本机私有状态（协作草稿等），再由调用方刷新页面清空组件内存。
 */
export const authState = reactive({
  status: 'idle', // idle | loading | ready | unconfigured | error
  user: null,
  providers: { email: false, github: false },
  message: ''
})

// 协作修订草稿、线索草稿等应用私有本机数据（ctamap: / ctamap. 命名空间）
const PRIVATE_STORAGE_PREFIXES = ['ctamap:', 'ctamap.']
let inFlight = null
let sequence = 0

export function loadAuthSession({ force = false, fetchImpl } = {}) {
  if (!force && authState.status === 'ready') return Promise.resolve(authState)
  if (!force && inFlight) return inFlight
  if (force) clearSessionFetchCache()

  const current = ++sequence
  authState.status = 'loading'
  authState.message = ''

  const promise = fetchAuthSession({ fetchImpl })
    .then((result) => {
      if (current !== sequence) return authState
      authState.user = result.user
      authState.providers = result.providers
      authState.status = 'ready'
      authState.message = ''
      return authState
    })
    .catch((error) => {
      if (current !== sequence) return authState
      authState.user = null
      authState.providers = { email: false, github: false }
      if (error instanceof AuthApiError && error.status === 503) {
        authState.status = 'unconfigured'
        authState.message = error.message || '登录服务尚未配置。'
      } else {
        authState.status = 'error'
        authState.message =
          (error && typeof error.message === 'string' && error.message.trim()) ||
          '无法获取登录状态，请稍后重试。'
      }
      return authState
    })
    .finally(() => {
      if (inFlight === promise) inFlight = null
    })

  inFlight = promise
  return promise
}

function removePrivateKeys(getStorage) {
  try {
    const storage = getStorage()
    if (!storage || typeof storage.key !== 'function' || typeof storage.removeItem !== 'function') return
    const keys = []
    const length = Number(storage.length) || 0
    for (let index = 0; index < length; index += 1) {
      const key = storage.key(index)
      if (
        typeof key === 'string' &&
        PRIVATE_STORAGE_PREFIXES.some((prefix) => key.startsWith(prefix))
      ) {
        keys.push(key)
      }
    }
    for (const key of keys) storage.removeItem(key)
  } catch {
    /* 存储不可用时忽略 */
  }
}

export function applyUser(user) {
  // 使任何先前发出的会话请求失效，避免旧请求稍后返回时覆盖刚登录的用户。
  sequence += 1
  inFlight = null
  clearSessionFetchCache()
  authState.user = user
  authState.status = 'ready'
  authState.message = ''
}

export function clearPrivateState() {
  if (typeof window === 'undefined') return
  removePrivateKeys(() => window.localStorage)
  removePrivateKeys(() => window.sessionStorage)
}

export async function logoutCurrentUser({ fetchImpl } = {}) {
  await apiLogout({ fetchImpl })
  // 使退出前发出的会话请求失效，避免旧请求稍后返回时把用户状态重新置为已登录。
  sequence += 1
  inFlight = null
  clearSessionFetchCache()
  authState.user = null
  authState.status = 'ready'
  authState.message = ''
  clearPrivateState()
}
