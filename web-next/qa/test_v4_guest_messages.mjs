/*
 * V4 留言板免登录改版 QA：
 * - 所有访客只留用户名与邮箱（顶层 username/email，1–60 / ≤254），无账号、会话与登录门槛。
 * - 公开留言 POST /api/clues/public JSON -> 201 { sourceKey }；
 *   GET /api/clues/public 保留原结构，author 为公开用户名，永不返回 email。
 * - 私密线索 POST /api/clues multipart -> 201 { id }，仅编号回执，不展示私密列表或附件 URL。
 * - 邮箱仅用于回复联系、不在留言板公开；不承诺邮件已发送。
 * - 联系信息不写入草稿、URL、日志、本地持久存储或公开页面。
 * Run: node --test qa/test_v4_guest_messages.mjs
 */
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { parse, compileScript, compileTemplate, compileStyle } from '@vue/compiler-sfc'

import {
  GUEST_FIELD_MAX,
  PUBLIC_FIELD_MAX,
  sanitizeFields,
  validateGuestContact,
  validatePublicMessage
} from '../src/clues/contract.js'
import {
  ClueApiError,
  listPublicClues,
  submitClue,
  submitPublicMessage
} from '../src/clues/api.js'
import {
  DRAFT_PREFIX,
  clearDraft,
  draftStorageKey,
  loadDraft,
  saveDraft
} from '../src/clues/draft.js'

const ROOT = fileURLToPath(new URL('../', import.meta.url))

function jsonResponse(data, status = 200) {
  const text = typeof data === 'string' ? data : JSON.stringify(data)
  return { ok: status >= 200 && status < 300, status, text: async () => text }
}

function mockFetch(handler) {
  const calls = []
  const fn = async (url, options = {}) => {
    const call = { url, options }
    calls.push(call)
    return handler(call, calls.length)
  }
  fn.calls = calls
  return fn
}

function mockFile(name, size = 16) {
  const blob = new Blob([new Uint8Array(size)], { type: 'application/octet-stream' })
  Object.defineProperty(blob, 'name', { value: name, enumerable: true })
  return blob
}

class MemoryStorage {
  constructor() {
    this.map = new Map()
  }
  get length() {
    return this.map.size
  }
  key(index) {
    return Array.from(this.map.keys())[index] ?? null
  }
  getItem(key) {
    return this.map.has(key) ? this.map.get(key) : null
  }
  setItem(key, value) {
    this.map.set(key, String(value))
  }
  removeItem(key) {
    this.map.delete(key)
  }
}

function read(relative) {
  return readFileSync(resolve(ROOT, relative), 'utf8')
}

/* ---------- 1. 访客联系信息校验 ---------- */

test('guest contact：用户名必填 1–60，邮箱必填且 ≤254，仅凭联系信息即可留言', () => {
  assert.equal(GUEST_FIELD_MAX.username, 60)
  assert.equal(GUEST_FIELD_MAX.email, 254)

  const missing = validateGuestContact({})
  assert.equal(missing.ok, false)
  assert.deepEqual(Object.keys(missing.errors).sort(), ['email', 'username'])

  assert.equal(validateGuestContact({ username: 'a', email: 'a@b.co' }).ok, true)
  assert.equal(validateGuestContact({ username: 'a'.repeat(60), email: 'a@b.co' }).ok, true)
  assert.equal(validateGuestContact({ username: 'a'.repeat(61), email: 'a@b.co' }).ok, false)
  assert.equal(validateGuestContact({ username: '  ', email: 'a@b.co' }).ok, false)
  assert.equal(validateGuestContact({ username: '访客', email: 'a'.repeat(65) + '@b.co' }).ok, false, '本地段最长 64')
  assert.equal(validateGuestContact({ username: '访客', email: 'a'.repeat(64) + '@b.co' }).ok, true)
  const maxDomain = `${'b'.repeat(63)}.${'c'.repeat(63)}.${'d'.repeat(61)}`
  const maxEmail = `${'a'.repeat(64)}@${maxDomain}`
  assert.equal(maxEmail.length, 254)
  assert.equal(validateGuestContact({ username: '访客', email: maxEmail }).ok, true)
  const longEmail = `${'a'.repeat(65)}@${maxDomain}`
  assert.equal(longEmail.length, 255)
  assert.equal(validateGuestContact({ username: '访客', email: longEmail }).ok, false, '总长 ≤254')
  assert.equal(validateGuestContact({ username: '访客', email: 'no-at-sign' }).ok, false)
  assert.equal(validateGuestContact({ username: '访客', email: 'a b@c' }).ok, false)
  assert.equal(validateGuestContact({ username: '访客', email: 'a@b' }).ok, false, '点分域名必需')
  // 与 GuestContact.vue / guest-access.mjs 同口径：无空白、不得冒充官方。
  assert.equal(validateGuestContact({ username: '张 三', email: 'a@b.co' }).ok, false)
  assert.equal(validateGuestContact({ username: 'admin', email: 'a@b.co' }).ok, false)
  assert.equal(validateGuestContact({ username: '管理员团队', email: 'a@b.co' }).ok, false)
  assert.equal(validateGuestContact({ username: '浙江大学历史地理团队', email: 'a@b.co' }).ok, true)
})

test('public message payload：username/email/body 顶层字段，body 1–5000，移除 author 参数', () => {
  assert.equal(validatePublicMessage({}).ok, false)
  assert.equal(validatePublicMessage({ username: '访客', email: 'a@b.co', body: '' }).ok, false)
  assert.equal(
    validatePublicMessage({ username: '访客', email: 'a@b.co', body: 'x'.repeat(PUBLIC_FIELD_MAX.publicBody + 1) }).ok,
    false
  )
  const max = validatePublicMessage({
    username: '访客',
    email: 'a@b.co',
    body: 'x'.repeat(PUBLIC_FIELD_MAX.publicBody)
  })
  assert.equal(max.ok, true)

  const check = validatePublicMessage({
    username: ' 公开用户名 ',
    email: ' guest@example.invalid ',
    body: ' 留言正文\n第二行 ',
    author: 'legacy-author'
  })
  assert.equal(check.ok, true)
  assert.deepEqual(check.data, {
    username: '公开用户名',
    email: 'guest@example.invalid',
    body: '留言正文\n第二行',
    source: ''
  })
  assert.equal('author' in check.data, false)
})

/* ---------- 2. 公开留言与公开列表 API ---------- */

test('POST /api/clues/public：匿名 JSON {username,email,body}，201 {sourceKey}；无 author 无登录态', async () => {
  const fetchImpl = mockFetch(() => jsonResponse({ sourceKey: 'message:qa-1' }, 201))
  const result = await submitPublicMessage({
    username: '公开用户名',
    email: 'guest@example.invalid',
    body: '合成留言',
    author: '不应发送',
    fetchImpl
  })
  assert.deepEqual(result, { sourceKey: 'message:qa-1' })
  assert.equal(fetchImpl.calls.length, 1, '只发一次 POST，无任何会话探测')
  const { url, options } = fetchImpl.calls[0]
  assert.equal(url, '/api/clues/public')
  assert.equal(options.method, 'POST')
  assert.equal(options.credentials, 'omit')
  assert.equal(options.headers['Content-Type'], 'application/json')
  assert.deepEqual(JSON.parse(options.body), {
    username: '公开用户名',
    email: 'guest@example.invalid',
    body: '合成留言'
  })
  assert.equal('author' in JSON.parse(options.body), false)

  // 校验失败不发请求（负向断言）
  const noRequest = mockFetch(() => jsonResponse({ sourceKey: 'never' }, 201))
  for (const bad of [
    { username: '', email: 'a@b.co', body: '正文' },
    { username: '访客', email: '', body: '正文' },
    { username: '访客', email: 'bad', body: '正文' },
    { username: '访客', email: 'a@b.co', body: '   ' }
  ]) {
    const error = await submitPublicMessage({ ...bad, fetchImpl: noRequest })
      .then(() => null)
      .catch(err => err)
    assert.equal(error instanceof ClueApiError, true)
    assert.equal(error.kind, 'validation')
  }
  assert.equal(noRequest.calls.length, 0)
})

test('GET /api/clues/public：threads=1 保留原字段，author 为公开用户名，丢弃 email 与 sourceUrl', async () => {
  const fetchImpl = mockFetch(() => jsonResponse({
    items: [
      {
        sourceKey: 'message:qa-root',
        body: '根留言',
        author: '公开用户名',
        email: 'root@example.invalid',
        time: '2026-12-27T00:00:00.000Z',
        source: '地方志',
        sourceUrl: 'https://example.invalid/private',
        parentSourceKey: null,
        owner: 'private-owner'
      },
      {
        sourceKey: 'message:qa-reply',
        body: '管理员回复',
        author: '管理员',
        email: 'admin@example.invalid',
        time: '2026-12-27T00:01:00.000Z',
        source: null,
        sourceUrl: null,
        parentSourceKey: 'message:qa-root',
        status: 'accepted'
      }
    ],
    nextOffset: 2
  }))
  const result = await listPublicClues({ limit: 20, offset: 0, threads: true, fetchImpl })
  const { url, options } = fetchImpl.calls[0]
  assert.equal(url, '/api/clues/public?limit=20&offset=0&threads=1')
  assert.equal(options.method, 'GET')
  assert.equal(options.credentials, 'omit')
  assert.equal(result.nextOffset, 2)
  assert.equal(result.items.length, 2)
  const [root, reply] = result.items
  assert.equal(root.author, '公开用户名')
  assert.equal(root.parentSourceKey, '')
  assert.equal(reply.parentSourceKey, 'message:qa-root')
  assert.deepEqual(Object.keys(root).sort(), [
    'author', 'body', 'parentSourceKey', 'source', 'sourceKey', 'time'
  ])
  const serialized = JSON.stringify(result)
  assert.equal(serialized.includes('@example.invalid'), false)
  assert.equal(serialized.includes('sourceUrl'), false)
  assert.equal(serialized.includes('private-owner'), false)
})

/* ---------- 3. 私密线索：仅编号回执 ---------- */

test('POST /api/clues：multipart 必填 username/email/description，保留地图、证据附件与公开选项，201 {id}', async () => {
  const fetchImpl = mockFetch(() => jsonResponse({ id: '9001' }, 201))
  const result = await submitClue({
    fields: {
      description: ' 私密线索描述 ',
      source: ' 地方志 ',
      year: '2024',
      level: 'county',
      province: '370000',
      featureId: 'f-1',
      name: '济南市'
    },
    file: mockFile('证据.PDF', 32),
    publicFields: {
      release: true,
      publicBody: '公开正文',
      publicAuthor: '公开署名',
      publicTime: '2024年',
      publicSource: '公开来源'
    },
    contact: { username: ' 访客甲 ', email: ' guest@example.invalid ' },
    fetchImpl
  })
  assert.deepEqual(result, { id: '9001' })
  assert.equal(fetchImpl.calls.length, 1)
  const { url, options } = fetchImpl.calls[0]
  assert.equal(url, '/api/clues')
  assert.equal(options.method, 'POST')
  assert.equal(options.credentials, 'omit')
  const form = options.body
  assert.equal(form.get('username'), '访客甲')
  assert.equal(form.get('email'), 'guest@example.invalid')
  assert.equal(form.get('description'), '私密线索描述')
  assert.equal(form.get('source'), '地方志')
  assert.equal(form.get('year'), '2024')
  assert.equal(form.get('level'), 'county')
  assert.equal(form.get('province'), '370000')
  assert.equal(form.get('featureId'), 'f-1')
  assert.equal(form.get('name'), '济南市')
  assert.equal(form.get('file').name, '证据.PDF')
  assert.equal(form.get('publicRelease'), '1')
  assert.equal(form.get('publicBody'), '公开正文')
  assert.equal(form.has('author'), false)

  // 缺少必填联系方式或描述时不发请求（负向断言）
  const noRequest = mockFetch(() => jsonResponse({ id: 'never' }, 201))
  for (const payload of [
    { fields: { description: '缺联系方式' } },
    { fields: { description: '缺邮箱' }, contact: { username: '甲', email: '' } },
    { fields: { description: '   ' }, contact: { username: '甲', email: 'a@b.co' } }
  ]) {
    const error = await submitClue({ ...payload, fetchImpl: noRequest }).then(() => null).catch(err => err)
    assert.equal(error.kind, 'validation')
  }
  assert.equal(noRequest.calls.length, 0)
})

/* ---------- 4. 联系信息绝不进入草稿/URL/日志/公开模型 ---------- */

test('draft：只按地图场景保存白名单文本，联系方式被剥离，不接触持久化存储', () => {
  const scene = { year: '2024', level: 'county', province: '370000', featureId: 'f-1', name: '济南市' }
  const key = draftStorageKey(scene)
  assert.equal(key.startsWith(DRAFT_PREFIX), true)
  assert.equal(key.includes('@'), false)
  assert.notEqual(key, draftStorageKey({ ...scene, featureId: 'f-2' }))

  const storage = new MemoryStorage()
  saveDraft(scene, {
    description: '草稿正文',
    username: 'must-strip-username',
    email: 'must-strip@example.invalid'
  }, storage)
  const stored = Array.from(storage.map.values())[0]
  assert.equal(stored.includes('must-strip-username'), false)
  assert.equal(stored.includes('must-strip@example.invalid'), false)
  assert.equal(stored.includes('email'), false)
  const loaded = loadDraft(scene, storage)
  assert.equal(loaded.description, '草稿正文')
  assert.equal('username' in loaded, false)
  assert.equal('email' in loaded, false)
  assert.equal(clearDraft(scene, storage), true)
  assert.equal(loadDraft(scene, storage), null)

  const draftSource = read('src/clues/draft.js')
  assert.match(draftSource, /window\.sessionStorage/)
  assert.equal(/localStorage/i.test(draftSource), false)
  assert.equal(draftSource.includes('username'), false)
  assert.equal(draftSource.includes('email'), false)
})

test('sanitizeFields / 白名单：联系信息不在表单字段或草稿字段内', () => {
  const cleaned = sanitizeFields({
    description: '正文',
    source: '来源',
    year: '2024',
    username: '甲',
    email: 'a@b.co'
  })
  assert.deepEqual(Object.keys(cleaned).sort(), ['description', 'featureId', 'level', 'name', 'province', 'source', 'year'])
  assert.equal(cleaned.email, undefined)
  assert.equal(cleaned.username, undefined)
})

/* ---------- 5. 页面静态结构与无障碍/隐私断言 ---------- */

test('Clues.vue：SFC 编译通过（脚本、模板、scoped 样式）', () => {
  const filename = `${ROOT}/src/views/Clues.vue`
  const source = read(filename)
  const { descriptor, errors } = parse(source, { filename })
  assert.equal(errors.length, 0)
  const script = compileScript(descriptor, { id: 'v4-guest' })
  const template = compileTemplate({
    source: descriptor.template.content,
    filename,
    id: 'v4-guest',
    scoped: true,
    compilerOptions: { bindingMetadata: script.bindings }
  })
  assert.equal(template.errors.length, 0, template.errors.map(String).join('\n'))
  for (const style of descriptor.styles) {
    const compiled = compileStyle({
      source: style.content,
      filename,
      id: 'data-v-v4-guest',
      scoped: style.scoped
    })
    assert.equal(compiled.errors.length, 0, compiled.errors.map(String).join('\n'))
  }
})

test('Clues.vue：复用 GuestContact，两个表单均用 username/email v-model 与唯一 id-prefix', () => {
  const source = read('src/views/Clues.vue')
  assert.match(source, /import GuestContact from '\.\.\/components\/GuestContact\.vue'/)
  assert.match(
    source,
    /<GuestContact[\s\S]*?v-model:username="messageForm\.username"[\s\S]*?v-model:email="messageForm\.email"[\s\S]*?id-prefix="guestbook-contact"/
  )
  assert.match(
    source,
    /<GuestContact[\s\S]*?v-model:username="contact\.username"[\s\S]*?v-model:email="contact\.email"[\s\S]*?id-prefix="clue-contact"/
  )
  assert.equal(source.includes('v-model="messageForm.author"'), false)
  assert.equal(source.includes('v-model="messageForm.username"'), false, '用户名必须经 GuestContact 绑定')
  assert.equal(source.includes('v-model="messageForm.email"'), false, '邮箱必须经 GuestContact 绑定')
})

test('Clues.vue：无登录/账号/会话/假“我的提交”，无私有列表与附件下载地址', () => {
  const source = read('src/views/Clues.vue')
  for (const forbidden of [
    '/api/auth/session',
    'fetchAuthSession',
    '/login',
    'loginHref',
    'login-gate',
    'sessionStatus',
    'loadSession',
    'expireSession',
    '我的提交',
    'historyItems',
    'historyStatus',
    'statusFilter',
    'listClues',
    'clueFileUrl',
    'fileUrl',
    '下载附件',
    'v-html',
    'localStorage',
    'sessionStorage',
    'item.email',
    'sourceUrl'
  ]) {
    assert.equal(source.includes(forbidden), false, `Clues.vue 不得包含 ${forbidden}`)
  }
  assert.equal(/v-if="!user"|v-else-if="!user"|currentUser|user\.value/.test(source), false)
  assert.equal(/history\.(pushState|replaceState)/.test(source), false)
  assert.equal(source.includes('location.search ='), false)
  assert.equal(/console\.(log|info|warn|error)/.test(source), false)
})

test('Clues.vue：清晰表单、地图关联、附件、编号回执与真实隐私声明', () => {
  const source = read('src/views/Clues.vue')
  // 公开留言表单
  assert.match(source, /id="guestbook-compose-title"/)
  assert.match(source, /@submit\.prevent="onPublicSubmit"/)
  assert.match(source, /v-model="messageForm\.body"/)
  assert.match(source, /PUBLIC_FIELD_MAX\.publicBody/)
  assert.match(source, /validatePublicMessage\(messageForm\)/)
  assert.match(source, /submitPublicMessage\(\{[\s\S]*?username: check\.data\.username[\s\S]*?email: check\.data\.email[\s\S]*?body: check\.data\.body/)
  // 公开列表与管理员回复（只读展示）
  assert.match(source, /id="guestbook-title"/)
  assert.match(source, /buildPublicThreadForest/)
  assert.match(source, /<PublicClueThread/)
  assert.match(source, /threads: true/)
  assert.match(source, /消息|留言加载|读取公开留言/)
  // 私密线索保留内容、地图上下文、公开选项、证据附件
  assert.match(source, /@submit\.prevent="onSubmit"/)
  assert.match(source, /v-model="fields\.description"/)
  assert.match(source, /v-model="fields\.source"/)
  assert.match(source, /v-model="fields\.year"/)
  assert.match(source, /v-model="fields\.level"/)
  assert.match(source, /v-model="fields\.province"/)
  assert.match(source, /v-model="fields\.featureId"/)
  assert.match(source, /v-model="fields\.name"/)
  assert.match(source, /@drop\.prevent="onDrop"/)
  assert.match(source, /ALLOWED_ACCEPT/)
  assert.match(source, /validateAttachment/)
  assert.match(source, /publicRelease/)
  // 私密提交只显示编号回执，不展示列表或附件 URL
  assert.ok(source.includes('<details class="private-mode" :open="urlContext.hasContext || undefined">'))
  assert.ok(source.indexOf('<details class="private-mode"') < source.indexOf('<section class="panel guestbook"'))
  assert.match(source, /提交编号/)
  assert.match(source, /receipt\.value = \{ id, publicRequested \}/)
  assert.match(source, /不提供私密记录列表或附件下载链接/)
  assert.match(source, /submitClue\(\{[\s\S]*?contact: \{ username: contact\.username, email: contact\.email \}/)
  // 隐私声明与不谎报邮件
  assert.match(source, /用户名(会|与留言内容将)?公开展示/)
  assert.match(source, /邮箱仅用于回复联系，不在留言板公开/)
  assert.equal(/已发送|发送邮件|邮件已发送|邮件提醒已|将发送邮件|会发送邮件/.test(source), false)
  assert.equal(source.includes('审核状态'), false)
  assert.equal(source.includes('审核反馈'), false)
  // 高对比/手机/键盘可访问
  assert.match(source, /aria-live="polite"/)
  assert.match(source, /role="status"/)
  assert.match(source, /role="alert"/)
  assert.match(source, /:aria-invalid=/)
  assert.match(source, /aria-describedby/)
  assert.match(source, /@media \(max-width: 720px\)/)
  assert.match(source, /@media \(prefers-reduced-motion: reduce\)/)
  assert.match(source, /min-height: 44px|min-height: 46px/)
  assert.match(source, /var\(--color-danger-text\)/)
  assert.match(source, /var\(--color-accent-contrast\)/)
})

test('clues API 模块导出：仅公开读 + 两个免登录提交，无会话探测', () => {
  const source = read('src/clues/api.js')
  assert.doesNotMatch(source, /fetchAuthSession|sessionFetch|fetchSessionText|auth\/session/)
  assert.equal((source.match(/credentials: 'omit'/g) || []).length, 3)
  assert.doesNotMatch(source, /credentials: 'same-origin'/)
})

test('公开页面不出现联系邮箱或分页泄露内部字段；POST 不经过会话', async () => {
  const fetchImpl = mockFetch(() => jsonResponse({ sourceKey: 'message:qa-2' }, 201))
  await submitPublicMessage({ username: '访客', email: 'private@example.invalid', body: '正文', fetchImpl })
  assert.equal(fetchImpl.calls.some(call => String(call.url).includes('/api/auth/session')), false)
  assert.equal(fetchImpl.calls.some(call => String(call.url).includes('email=')), false)
  assert.equal(fetchImpl.calls[0].options.credentials, 'omit')

  const messageCard = read('src/clues/PublicClueThread.vue')
  assert.equal(messageCard.includes('email'), false)
  assert.equal(messageCard.includes('sourceUrl'), false)
  assert.match(messageCard, /\{\{ item\.author \|\| '匿名' \}\}/)
})
