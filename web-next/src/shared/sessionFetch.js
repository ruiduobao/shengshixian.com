/*
 * 同源 session 探测的短时合并层。
 *
 * 同一页面内 App 导航、懒加载视图和编辑器可能同时探测同一个 session 端点
 * （/api/auth/session 或 /api/session）。本模块只合并短时间内的相同 GET 文本响应，
 * 不写入持久化存储，也不改变调用方各自的响应校验与错误文案；传入自定义
 * fetchImpl 的调用方直接绕过本层，保持测试与依赖注入语义。
 *
 * 身份/会话隔离：所有内存任务绑定创建时的会话代次；clearSessionFetchCache()
 * 递增代次并中止/丢弃旧任务，登录、退出、切换身份或强制刷新后，旧代次响应
 * 即使迟到也绝不会交给新身份/新会话的调用方，也不会重新写入合并缓存。
 */

const tasks = new Map()
const SESSION_TEXT_TTL = 1000
let sessionGeneration = 0

async function directFetchText(url, { fetchImpl, signal } = {}) {
  const doFetch = typeof fetchImpl === 'function'
    ? fetchImpl
    : (input, init) => fetch(input, init)
  const response = await doFetch(url, {
    method: 'GET',
    headers: { Accept: 'application/json' },
    credentials: 'same-origin',
    cache: 'no-store',
    signal
  })
  if (!response) throw new TypeError('session service returned no response')
  let text = ''
  if (typeof response.text === 'function') {
    text = await response.text()
  } else if (typeof response.json === 'function') {
    const data = await response.json()
    text = data === undefined ? '' : JSON.stringify(data)
  }
  return {
    status: Number(response.status) || 0,
    ok: Boolean(response.ok),
    text: typeof text === 'string' ? text : ''
  }
}

function cloneRaw(raw) {
  return { status: raw.status, ok: raw.ok, text: raw.text }
}

function abortError() {
  const error = new Error('请求已取消')
  error.name = 'AbortError'
  error.aborted = true
  return error
}

function retireEntry(key, entry) {
  entry.cancelled = true
  if (!entry.done) {
    try { entry.controller.abort() } catch { /* ignore */ }
  }
  if (tasks.get(key) === entry) tasks.delete(key)
  for (const subscriber of [...entry.subscribers]) {
    try { subscriber.cleanup?.() } catch { /* ignore */ }
    try { subscriber.reject?.(abortError()) } catch { /* ignore */ }
  }
  entry.subscribers.clear()
}

export function fetchSessionText(url, { signal, fetchImpl, force = false } = {}) {
  if (typeof fetchImpl === 'function') return directFetchText(url, { fetchImpl, signal })
  if (signal && signal.aborted) return Promise.reject(abortError())

  const key = String(url || '')
  const now = Date.now()
  let entry = tasks.get(key)
  if (entry && (force || entry.generation !== sessionGeneration)) {
    retireEntry(key, entry)
    entry = null
  }
  if (entry && entry.done && entry.expiresAt && now >= entry.expiresAt) {
    tasks.delete(key)
    entry = null
  }
  if (!entry) {
    const task = {
      done: false,
      expiresAt: 0,
      cancelled: false,
      generation: sessionGeneration,
      subscribers: new Set()
    }
    const controller = new AbortController()
    task.controller = controller
    task.promise = directFetchText(key, { signal: controller.signal })
      .then(
        (raw) => {
          task.done = true
          if (task.cancelled || task.generation !== sessionGeneration) {
            if (tasks.get(key) === task) tasks.delete(key)
            throw abortError()
          }
          // Only cache successful HTTP responses for the short coalescing TTL;
          // 401/404/503 stay shareable for concurrent subscribers but must not
          // suppress an immediate explicit retry.
          task.expiresAt = raw && raw.ok ? Date.now() + SESSION_TEXT_TTL : 0
          task.raw = raw
          if (!task.expiresAt && tasks.get(key) === task) tasks.delete(key)
          return raw
        },
        (error) => {
          task.done = true
          if (tasks.get(key) === task) tasks.delete(key)
          throw error
        }
      )
    task.promise.catch(() => {})
    tasks.set(key, task)
    entry = task
  }

  return new Promise((resolve, reject) => {
    const subscriber = { cleanup: null, reject: null }
    const cleanup = () => {
      entry.subscribers.delete(subscriber)
      if (signal) signal.removeEventListener('abort', onAbort)
    }
    const onAbort = () => {
      cleanup()
      reject(abortError())
      if (!entry.subscribers.size && !entry.done) {
        entry.cancelled = true
        try { entry.controller.abort() } catch { /* ignore */ }
        if (tasks.get(key) === entry) tasks.delete(key)
      }
    }
    subscriber.cleanup = cleanup
    subscriber.reject = reject
    entry.subscribers.add(subscriber)
    if (signal) signal.addEventListener('abort', onAbort, { once: true })
    entry.promise.then(
      (raw) => {
        if (!entry.subscribers.has(subscriber)) return
        cleanup()
        if (entry.cancelled || entry.generation !== sessionGeneration) {
          reject(abortError())
          return
        }
        resolve(cloneRaw(raw))
      },
      (error) => {
        if (!entry.subscribers.has(subscriber)) return
        cleanup()
        reject(error)
      }
    )
  })
}

export function clearSessionFetchCache() {
  sessionGeneration += 1
  for (const [key, entry] of [...tasks.entries()]) {
    retireEntry(key, entry)
  }
}

export const SESSION_FETCH_INTERNALS = Object.freeze({
  SESSION_TEXT_TTL,
  // 测试辅助：清空内存合并状态并递增会话代次
  reset() { clearSessionFetchCache() }
})
