import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { parse, compileScript, compileTemplate, compileStyle } from '@vue/compiler-sfc'

import {
  ALLOWED_EXTENSIONS,
  FIELD_MAX,
  GUEST_FIELD_MAX,
  MAX_FILE_BYTES,
  buildFormData,
  cleanFileName,
  cleanText,
  createEmptyFields,
  createEmptyPublicFields,
  fileExtension,
  formatBytes,
  formatDate,
  hasFieldContent,
  levelLabel,
  normalizeLevel,
  normalizePublicClue,
  normalizePublicClueList,
  normalizeYear,
  parseMapContext,
  sanitizeErrorText,
  sanitizeFields,
  validateAttachment,
  validateClueForm,
  validateGuestContact,
  validatePublicFields,
  validatePublicMessage
} from './contract.js'
import {
  ClueApiError,
  listPublicClues,
  submitClue,
  submitPublicMessage
} from './api.js'
import {
  DRAFT_PREFIX,
  clearDraft,
  draftStorageKey,
  loadDraft,
  mapSceneKey,
  saveDraft
} from './draft.js'

const ROOT = fileURLToPath(new URL('../../', import.meta.url))

function jsonResponse(data, status = 200) {
  const text = typeof data === 'string' ? data : JSON.stringify(data)
  return {
    ok: status >= 200 && status < 300,
    status,
    text: async () => text
  }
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

function mockFile(name, size = 12) {
  const blob = new Blob([new Uint8Array(size)], { type: 'application/octet-stream' })
  Object.defineProperty(blob, 'name', { value: name, enumerable: true })
  return blob
}

class MemoryStorage {
  constructor(initial = {}) {
    this.map = new Map(Object.entries(initial))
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

/* ---------- URL 关联上下文 ---------- */

test('parseMapContext：读取地图 URL 五个关联字段', () => {
  const ctx = parseMapContext('?year=2024&level=county&province=370000&featureId=f-1&name=%E6%B5%8E%E5%8D%97%E5%B8%82')
  assert.deepEqual(ctx, {
    year: '2024',
    level: 'county',
    province: '370000',
    featureId: 'f-1',
    name: '济南市',
    hasContext: true
  })
})

test('parseMapContext：兼容层级别名、无效年份与 all 省份', () => {
  const ctx = parseMapContext('?year=1800&level=%E5%9C%B0%E7%BA%A7&province=all&name=')
  assert.equal(ctx.year, '')
  assert.equal(ctx.level, 'prefecture')
  assert.equal(ctx.province, '')
  assert.equal(ctx.hasContext, true)
  const empty = parseMapContext('')
  assert.equal(empty.hasContext, false)
})

test('parseMapContext：控制字符与超长文本被清理', () => {
  const ctx = parseMapContext(`?year=2024&featureId=${'x'.repeat(200)}&name=%E6%B5%8E%0A%E5%8D%97`)
  assert.equal(ctx.featureId.length, FIELD_MAX.featureId)
  assert.equal(ctx.name, '济 南')
})

/* ---------- 文本、附件与私有线索表单 ---------- */

test('cleanText / cleanFileName / normalizeLevel / normalizeYear', () => {
  assert.equal(cleanText('  a\n\tb  '), 'a b')
  assert.equal(cleanText('a\r\nb', 0, { multiline: true }), 'a\nb')
  assert.equal(cleanText(null), '')
  assert.equal(cleanText('abcdef', 3), 'abc')
  assert.equal(cleanFileName('C:\\dir\\file.pdf'), 'file.pdf')
  assert.equal(cleanFileName('a/b/c.png'), 'c.png')
  assert.equal(normalizeLevel('省级'), 'province')
  assert.equal(normalizeLevel('地级市'), 'prefecture')
  assert.equal(normalizeLevel('县级'), 'county')
  assert.equal(normalizeLevel('unknown'), '')
  assert.equal(normalizeYear(2024), '2024')
  assert.equal(normalizeYear('1948'), '')
  assert.equal(normalizeYear('2027'), '')
  assert.equal(levelLabel('county'), '县级')
})

test('validateAttachment：扩展名白名单与 16 MiB 上限', () => {
  assert.equal(ALLOWED_EXTENSIONS.includes('pdf'), true)
  assert.equal(validateAttachment(null).ok, false)
  assert.equal(validateAttachment({ name: 'a.exe', size: 10 }).ok, false)
  assert.equal(validateAttachment({ name: 'a.pdf', size: 0 }).ok, false)
  assert.equal(validateAttachment({ name: 'a.pdf', size: MAX_FILE_BYTES + 1 }).ok, false)
  assert.equal(validateAttachment({ name: 'a.PDF', size: MAX_FILE_BYTES }).ok, true)
  assert.equal(fileExtension('a.PDF'), 'pdf')
  assert.equal(fileExtension('noext'), '')
  assert.equal(formatBytes(1536), '1.5 KB')
  assert.equal(formatBytes(-1), '—')
  assert.equal(formatDate('2026-12-27T00:30:00'), '2026-12-27 00:30')
  assert.equal(sanitizeErrorText('  bad\nmessage  '), 'bad message')
})

test('validateClueForm：描述必填与字段校验', () => {
  const empty = validateClueForm(createEmptyFields())
  assert.equal(empty.ok, false)
  assert.match(empty.errors.description, /线索描述/)

  const tooLong = validateClueForm({ description: 'x'.repeat(FIELD_MAX.description + 1) })
  assert.equal(tooLong.ok, false)
  assert.match(tooLong.errors.description, /5000/)

  const badYear = validateClueForm({ description: '有内容', year: '1800' })
  assert.equal(badYear.ok, false)
  assert.match(badYear.errors.year, /1949/)

  const ok = validateClueForm({
    description: ' 某地撤县设区信息有误 ',
    source: ' 地方志 ',
    year: ' 2024 ',
    level: ' 省级 ',
    province: ' 370000 ',
    featureId: ' f-1 ',
    name: ' 济南市 '
  })
  assert.equal(ok.ok, true)
  assert.deepEqual(ok.data, {
    description: '某地撤县设区信息有误',
    source: '地方志',
    year: '2024',
    level: 'province',
    province: '370000',
    featureId: 'f-1',
    name: '济南市'
  })
})

/* ---------- 访客联系方式（所有访客必填，无需账号） ---------- */

test('validateGuestContact：用户名 1–60 与邮箱必填、≤254', () => {
  const empty = validateGuestContact({})
  assert.equal(empty.ok, false)
  assert.match(empty.errors.username, /用户名/)
  assert.match(empty.errors.email, /邮箱/)

  assert.equal(validateGuestContact({ username: ' ', email: 'a@b.co' }).ok, false)
  assert.equal(validateGuestContact({ username: 'x'.repeat(61), email: 'a@b.co' }).ok, false)
  assert.equal(validateGuestContact({ username: 'x'.repeat(60), email: 'a@b.co' }).ok, true)
  assert.equal(validateGuestContact({ username: '访客', email: '' }).ok, false)
  assert.equal(validateGuestContact({ username: '访客', email: 'not-an-email' }).ok, false)
  assert.equal(
    validateGuestContact({ username: '访客', email: `${'a'.repeat(65)}@b.com` }).ok,
    false,
    '本地段最长 64'
  )
  const maxDomain = `${'b'.repeat(63)}.${'c'.repeat(63)}.${'d'.repeat(61)}`
  const maxEmail = `${'a'.repeat(64)}@${maxDomain}`
  assert.equal(maxEmail.length, 254)
  assert.equal(validateGuestContact({ username: '访客', email: maxEmail }).ok, true)
  assert.equal(validateGuestContact({ username: '访客', email: `${'a'.repeat(64)}@${maxDomain}e` }).ok, false, '总长 ≤254')

  const ok = validateGuestContact({ username: ' 合成访客 ', email: ' guest@example.invalid ' })
  assert.equal(ok.ok, true)
  assert.deepEqual(ok.data, { username: '合成访客', email: 'guest@example.invalid' })
  assert.equal(GUEST_FIELD_MAX.username, 60)
  assert.equal(GUEST_FIELD_MAX.email, 254)
})

test('validatePublicMessage：公开留言必填 username/email/body，不再接受 author 参数', () => {
  assert.equal(validatePublicMessage({}).ok, false)
  assert.equal(validatePublicMessage({ body: '  ', username: '甲', email: 'a@b.co' }).ok, false)
  assert.equal(validatePublicMessage({ body: 'x'.repeat(5001), username: '甲', email: 'a@b.co' }).ok, false)
  assert.equal(validatePublicMessage({ body: '合法' }).ok, false)

  const ok = validatePublicMessage({
    username: ' 合成访客 ',
    email: ' guest@example.invalid ',
    body: ' 合成留言\n第二行 ',
    author: '不应保留的作者'
  })
  assert.equal(ok.ok, true)
  assert.deepEqual(ok.data, {
    username: '合成访客',
    email: 'guest@example.invalid',
    body: '合成留言\n第二行',
    source: ''
  })
  assert.equal('author' in ok.data, false)

  const sourceOk = validatePublicMessage({
    username: '甲',
    email: 'a@b.co',
    body: '正文',
    source: ' 地方志 '
  })
  assert.equal(sourceOk.data.source, '地方志')
})

/* ---------- multipart 与公开内容 ---------- */

test('buildFormData：私密线索顶层 username/email 必带，选填字段与单附件按需附加', () => {
  const plain = buildFormData(
    { description: '线索描述', year: '2024', level: 'county' },
    null,
    null,
    { username: ' 甲 ', email: ' a@b.co ' }
  )
  assert.equal(plain.get('description'), '线索描述')
  assert.equal(plain.get('year'), '2024')
  assert.equal(plain.get('level'), 'county')
  assert.equal(plain.get('username'), '甲')
  assert.equal(plain.get('email'), 'a@b.co')
  assert.equal(plain.has('author'), false)

  const noPublic = buildFormData({ description: '仅私有' }, null, null, { username: '甲', email: 'a@b.co' })
  assert.equal(noPublic.has('publicRelease'), false)
  assert.equal(noPublic.has('publicBody'), false)

  const published = buildFormData(
    { description: '私有描述', source: '来源' },
    mockFile('evidence.PDF', 12),
    {
      release: true,
      publicBody: ' 公开正文 ',
      publicAuthor: ' 公开署名 ',
      publicTime: ' 2024年 ',
      publicSource: ' 公开来源 '
    },
    { username: '甲', email: 'a@b.co' }
  )
  assert.equal(published.get('description'), '私有描述')
  assert.equal(published.get('source'), '来源')
  assert.equal(published.get('publicRelease'), '1')
  assert.equal(published.get('publicBody'), '公开正文')
  assert.equal(published.get('publicAuthor'), '公开署名')
  assert.equal(published.get('publicTime'), '2024年')
  assert.equal(published.get('publicSource'), '公开来源')
  assert.equal(published.get('username'), '甲')
  assert.equal(published.get('email'), 'a@b.co')
  const file = published.get('file')
  assert.equal(file.name, 'evidence.PDF')
})

test('sanitizeFields：只保留文本与地图关联字段，绝不携带联系方式', () => {
  const cleaned = sanitizeFields({
    description: '内容',
    source: '来源',
    year: '2024',
    level: 'province',
    province: '370000',
    featureId: 'f-1',
    name: '济南市',
    username: '不应保存',
    email: 'nope@example.invalid'
  })
  assert.deepEqual(Object.keys(cleaned).sort(), [
    'description', 'featureId', 'level', 'name', 'province', 'source', 'year'
  ])
  assert.equal(JSON.stringify(cleaned).includes('email'), false)
  assert.equal(JSON.stringify(cleaned).includes('username'), false)
  assert.equal(hasFieldContent(createEmptyFields()), false)
  assert.equal(hasFieldContent({ description: '有' }), true)
})

test('validatePublicFields：默认私有、勾选公开后公开正文必填并清理字段', () => {
  assert.deepEqual(createEmptyPublicFields(), {
    publicBody: '', publicAuthor: '', publicTime: '', publicSource: ''
  })
  const disabled = validatePublicFields({ publicBody: '未勾选内容' }, false)
  assert.equal(disabled.ok, true)
  assert.equal(disabled.release, false)

  const missing = validatePublicFields({ publicBody: '   ' }, true)
  assert.equal(missing.ok, false)
  assert.match(missing.errors.publicBody, /公开正文/)

  const valid = validatePublicFields({
    publicBody: ' 合成公开正文\n第二行 ',
    publicAuthor: ' 合成署名 ',
    publicTime: ' 2024年 ',
    publicSource: ' 合成来源 '
  }, true)
  assert.equal(valid.ok, true)
  assert.equal(valid.release, true)
  assert.deepEqual(valid.data, {
    publicBody: '合成公开正文\n第二行',
    publicAuthor: '合成署名',
    publicTime: '2024年',
    publicSource: '合成来源'
  })
})

/* ---------- 公开留言 API ---------- */

test('submitPublicMessage：匿名 POST JSON {username,email,body}，不发送 author、不带登录态', async () => {
  const fetchImpl = mockFetch(() => jsonResponse({ sourceKey: 'message:syn-1', extra: 'drop' }, 201))
  const result = await submitPublicMessage({
    username: ' 合成访客 ',
    email: ' guest@example.invalid ',
    body: ' 合成留言 ',
    author: '旧作者字段不应发送',
    fetchImpl
  })
  assert.deepEqual(result, { sourceKey: 'message:syn-1' })
  assert.equal(fetchImpl.calls.length, 1)
  const { url, options } = fetchImpl.calls[0]
  assert.equal(url, '/api/clues/public')
  assert.equal(options.method, 'POST')
  assert.equal(options.credentials, 'omit')
  assert.equal(options.cache, 'no-store')
  assert.equal(options.headers['Content-Type'], 'application/json')
  const payload = JSON.parse(options.body)
  assert.deepEqual(payload, {
    username: '合成访客',
    email: 'guest@example.invalid',
    body: '合成留言'
  })
  assert.equal('author' in payload, false)

  const withSource = mockFetch(() => jsonResponse({ sourceKey: 'message:syn-2' }, 201))
  await submitPublicMessage({
    username: '甲',
    email: 'a@b.co',
    body: '正文',
    source: ' 地方志 ',
    sourceUrl: ' https://example.invalid/a ',
    fetchImpl: withSource
  })
  assert.deepEqual(JSON.parse(withSource.calls[0].options.body), {
    username: '甲',
    email: 'a@b.co',
    body: '正文',
    source: '地方志',
    sourceUrl: 'https://example.invalid/a'
  })

  const invalidFetch = mockFetch(() => jsonResponse({ sourceKey: 'x' }, 201))
  const invalid = await submitPublicMessage({ username: '甲', email: 'a@b.co', body: ' ', fetchImpl: invalidFetch })
    .then(() => null)
    .catch(error => error)
  assert.equal(invalid instanceof ClueApiError, true)
  assert.equal(invalid.kind, 'validation')
  assert.equal(invalidFetch.calls.length, 0)

  const missingContact = await submitPublicMessage({ body: '正文', fetchImpl: invalidFetch })
    .then(() => null)
    .catch(error => error)
  assert.equal(missingContact.kind, 'validation')
  assert.equal(invalidFetch.calls.length, 0)

  const rejected = await submitPublicMessage({
    username: '甲', email: 'a@b.co', body: '合法', fetchImpl: mockFetch(() => jsonResponse({ error: '操作过于频繁' }, 429))
  }).then(() => null).catch(error => error)
  assert.equal(rejected.status, 429)
  assert.equal(rejected.message, '操作过于频繁')
})

test('listPublicClues：匿名 GET threads=1 归一化公开投影，author 为用户名且丢弃 email/sourceUrl', async () => {
  const fetchImpl = mockFetch(() => jsonResponse({
    items: [{
      sourceKey: 'message:syn-1',
      body: '合成正文',
      author: '合成用户名',
      email: 'must@never.invalid',
      time: '2026-12-27T00:00:00.000Z',
      source: '合成来源',
      sourceUrl: 'https://example.invalid/a',
      parentSourceKey: null,
      owner: 'must-drop'
    }],
    nextOffset: 20
  }))
  const result = await listPublicClues({ limit: 20, offset: 0, threads: true, fetchImpl })
  assert.equal(fetchImpl.calls.length, 1)
  const { url, options } = fetchImpl.calls[0]
  assert.equal(url, '/api/clues/public?limit=20&offset=0&threads=1')
  assert.equal(options.method, 'GET')
  assert.equal(options.credentials, 'omit')
  assert.equal(options.cache, 'no-store')
  assert.equal(result.nextOffset, 20)
  assert.equal(result.items.length, 1)
  const item = result.items[0]
  assert.equal(item.author, '合成用户名')
  assert.equal(item.email, undefined)
  assert.equal('email' in item, false)
  assert.equal('sourceUrl' in item, false)
  assert.equal('owner' in item, false)
  assert.equal(JSON.stringify(item).includes('must@never.invalid'), false)

  const invalid = await listPublicClues({ limit: 101, fetchImpl })
    .then(() => null)
    .catch(error => error)
  assert.equal(invalid.kind, 'validation')
  assert.equal(fetchImpl.calls.length, 1)
})

test('normalizePublicClue / normalizePublicClueList：白名单与 nextOffset 边界', () => {
  const item = normalizePublicClue({
    sourceKey: ' message:syn-1 ',
    body: ' 合成正文 ',
    author: ' 合成用户名 ',
    email: 'private@example.invalid',
    time: ' 2026-12-27 ',
    source: ' 合成来源 ',
    sourceUrl: ' https://example.invalid/a ',
    parentSourceKey: ' message:syn-0 ',
    owner: 'private-owner',
    status: 'accepted',
    file: { name: 'secret.pdf' },
    reviewReason: 'internal'
  })
  assert.deepEqual(Object.keys(item).sort(), [
    'author', 'body', 'parentSourceKey', 'source', 'sourceKey', 'time'
  ])
  assert.equal(JSON.stringify(item).includes('private@example.invalid'), false)
  assert.equal(JSON.stringify(item).includes('example.invalid'), false)
  assert.equal(JSON.stringify(item).includes('secret.pdf'), false)
  assert.equal(normalizePublicClue({ sourceKey: 'x' }), null)
  assert.equal(normalizePublicClue({ body: 'x' }), null)
  assert.equal(normalizePublicClue(null), null)

  assert.deepEqual(normalizePublicClueList({ items: [], nextOffset: null }), { items: [], nextOffset: null })
  assert.equal(normalizePublicClueList({ items: [], nextOffset: -1 }), null)
  assert.equal(normalizePublicClueList({ items: 'bad' }), null)
})

/* ---------- 私密线索 API（只返回编号回执） ---------- */

test('submitClue：multipart 顶层携带 username/email 与附件，成功仅返回 id', async () => {
  const fetchImpl = mockFetch(() => jsonResponse({ id: 42, sourceKey: 'secret' }, 201))
  const file = mockFile('evidence.pdf', 12)
  const result = await submitClue({
    fields: { description: ' 私有线索 ' },
    file,
    publicFields: {
      release: true,
      publicBody: ' 合成公开正文 ',
      publicAuthor: ' 合成署名 ',
      publicTime: ' 2024年 ',
      publicSource: ' 合成来源 '
    },
    contact: { username: ' 合成访客 ', email: ' guest@example.invalid ' },
    fetchImpl
  })
  assert.deepEqual(result, { id: '42' })
  assert.equal(fetchImpl.calls.length, 1)
  const { url, options } = fetchImpl.calls[0]
  assert.equal(url, '/api/clues')
  assert.equal(options.method, 'POST')
  assert.equal(options.credentials, 'omit')
  assert.equal(options.cache, 'no-store')
  const form = options.body
  assert.equal(form.get('description'), '私有线索')
  assert.equal(form.get('username'), '合成访客')
  assert.equal(form.get('email'), 'guest@example.invalid')
  assert.equal(form.get('publicRelease'), '1')
  assert.equal(form.get('publicBody'), '合成公开正文')
  assert.equal(form.get('publicAuthor'), '合成署名')
  assert.equal(form.get('publicTime'), '2024年')
  assert.equal(form.get('publicSource'), '合成来源')
  assert.equal(form.get('file').name, 'evidence.pdf')
  assert.equal(form.has('author'), false)
})

test('submitClue：缺少联系方式或内容非法时不发请求；错误分类正确', async () => {
  const fetchImpl = mockFetch(() => jsonResponse({ id: 1 }, 201))
  const missingContact = await submitClue({ fields: { description: '内容' }, fetchImpl })
    .then(() => null)
    .catch(error => error)
  assert.equal(missingContact.kind, 'validation')
  assert.equal(fetchImpl.calls.length, 0)

  const badEmail = await submitClue({
    fields: { description: '内容' },
    contact: { username: '甲', email: 'bad' },
    fetchImpl
  }).then(() => null).catch(error => error)
  assert.equal(badEmail.kind, 'validation')
  assert.equal(fetchImpl.calls.length, 0)

  const badFile = await submitClue({
    fields: { description: '内容' },
    file: { name: 'x.exe', size: 10 },
    contact: { username: '甲', email: 'a@b.co' },
    fetchImpl
  }).then(() => null).catch(error => error)
  assert.equal(badFile.kind, 'validation')
  assert.equal(fetchImpl.calls.length, 0)

  const badPublic = await submitClue({
    fields: { description: '内容' },
    publicFields: { release: true, publicBody: ' ' },
    contact: { username: '甲', email: 'a@b.co' },
    fetchImpl
  }).then(() => null).catch(error => error)
  assert.equal(badPublic.kind, 'validation')
  assert.equal(fetchImpl.calls.length, 0)

  const forbidden = await submitClue({
    fields: { description: '内容' },
    contact: { username: '甲', email: 'a@b.co' },
    fetchImpl: mockFetch(() => jsonResponse({ error: '请求来源无效' }, 403))
  }).then(() => null).catch(error => error)
  assert.equal(forbidden.status, 403)
  assert.equal(forbidden.kind, 'validation')

  const aborted = await submitClue({
    fields: { description: '内容' },
    contact: { username: '甲', email: 'a@b.co' },
    fetchImpl: async () => {
      const error = new Error('aborted')
      error.name = 'AbortError'
      throw error
    }
  }).then(() => null).catch(error => error)
  assert.equal(aborted.name, 'AbortError')
})

/* ---------- 草稿：只按地图场景隔离，绝不保存联系信息 ---------- */

test('draft：键只由地图场景决定，不保存 username/email 或附件', () => {
  const base = parseMapContext('?year=2024&level=county&province=370000&featureId=f-1&name=%E7%94%B2%E5%8E%BF')
  const otherFeature = parseMapContext('?year=2024&level=county&province=370000&featureId=f-2&name=%E7%94%B2%E5%8E%BF')
  const otherYear = parseMapContext('?year=2025&level=county&province=370000&featureId=f-1&name=%E7%94%B2%E5%8E%BF')
  const baseKey = draftStorageKey(base)
  assert.equal(baseKey.startsWith(`${DRAFT_PREFIX}:`), true)
  assert.equal(baseKey.includes('user'), false)
  assert.notEqual(baseKey, draftStorageKey(otherFeature))
  assert.notEqual(baseKey, draftStorageKey(otherYear))
  assert.equal(draftStorageKey(parseMapContext('')), `${DRAFT_PREFIX}:general`)
  assert.equal(mapSceneKey(base), mapSceneKey({ ...base }))

  // URL 中的联系信息参数不会被解析为地图场景，也不会进入草稿键。
  const polluted = parseMapContext('?username=someone&email=someone%40example.invalid')
  assert.equal(polluted.hasContext, false)
  assert.equal(draftStorageKey(polluted), `${DRAFT_PREFIX}:general`)

  const storage = new MemoryStorage()
  const saved = saveDraft(base, {
    description: '私有草稿',
    source: '来源',
    username: '不应保存的用户名',
    email: 'must-not-save@example.invalid',
    file: { name: 'secret.pdf' }
  }, storage)
  assert.equal(saved, true)
  assert.equal(storage.map.size, 1)
  const rawText = Array.from(storage.map.values())[0]
  assert.equal(rawText.includes('must-not-save@example.invalid'), false)
  assert.equal(rawText.includes('不应保存的用户名'), false)
  assert.equal(rawText.includes('secret.pdf'), false)
  const loaded = loadDraft(base, storage)
  assert.equal(loaded.description, '私有草稿')
  assert.equal(loaded.source, '来源')
  assert.equal('username' in loaded, false)
  assert.equal('email' in loaded, false)
  assert.equal(loadDraft(otherFeature, storage), null)

  assert.equal(clearDraft(base, storage), true)
  assert.equal(storage.map.size, 0)
  assert.equal(loadDraft(base, storage), null)

  // 异常数据/存储错误容错
  storage.setItem(baseKey, '{bad json')
  assert.equal(loadDraft(base, storage), null)
  storage.setItem(baseKey, JSON.stringify({ version: 999, description: '旧版本' }))
  assert.equal(loadDraft(base, storage), null)
  assert.equal(saveDraft(base, { description: '内容' }, { setItem() { throw new Error('quota') } }), false)
})

test('draft.js 只使用 sessionStorage，不接触 localStorage；源码不含联系信息字段', () => {
  const source = readFileSync(`${ROOT}/src/clues/draft.js`, 'utf8')
  assert.match(source, /window\.sessionStorage/)
  assert.equal(/localStorage/i.test(source), false)
  assert.equal(source.includes('username'), false)
  assert.equal(source.includes('email'), false)
  assert.equal(source.includes('identityKey'), false)
})

/* ---------- Clues.vue：SFC 编译与页面静态正负断言 ---------- */

test('Clues.vue 可通过 Vue SFC 编译（脚本、模板与 scoped 样式）', () => {
  const filename = `${ROOT}/src/views/Clues.vue`
  const source = readFileSync(filename, 'utf8')
  const { descriptor, errors } = parse(source, { filename })
  assert.equal(errors.length, 0)
  assert.ok(descriptor.scriptSetup)
  assert.ok(descriptor.template)

  const script = compileScript(descriptor, { id: 'clues-test' })
  assert.match(script.content, /submitClue/)
  const template = compileTemplate({
    source: descriptor.template.content,
    filename,
    id: 'clues-test',
    scoped: true,
    compilerOptions: { bindingMetadata: script.bindings }
  })
  assert.equal(template.errors.length, 0, template.errors.map(String).join('\n'))

  for (const style of descriptor.styles) {
    const compiled = compileStyle({
      source: style.content,
      filename,
      id: 'data-v-clues-test',
      scoped: style.scoped
    })
    assert.equal(compiled.errors.length, 0, compiled.errors.map(String).join('\n'))
  }
})

test('Clues.vue：免登录留言板、复用 GuestContact、保留地图上下文与附件能力', () => {
  const source = readFileSync(`${ROOT}/src/views/Clues.vue`, 'utf8')

  // 复用 GuestContact，两个表单均以 username/email + 唯一 id-prefix 绑定
  assert.match(source, /import GuestContact from '\.\.\/components\/GuestContact\.vue'/)
  assert.match(source, /<GuestContact[\s\S]*?v-model:username="messageForm\.username"[\s\S]*?v-model:email="messageForm\.email"[\s\S]*?id-prefix="guestbook-contact"/)
  assert.match(source, /<GuestContact[\s\S]*?v-model:username="contact\.username"[\s\S]*?v-model:email="contact\.email"[\s\S]*?id-prefix="clue-contact"/)

  // 公开留言表单精简：内容必填，无账号/密码/昵称字段
  assert.match(source, /v-model="messageForm\.body"/)
  assert.match(source, /@submit\.prevent="onPublicSubmit"/)
  assert.match(source, /validatePublicMessage/)
  assert.match(source, /submitPublicMessage\(/)
  assert.match(source, /threads: true/)
  assert.match(source, /PublicClueThread/)
  assert.match(source, /publicThreadTree/)

  // 私密线索保留地图关联、公开内容选择、附件拖放与编号回执
  assert.match(source, /@submit\.prevent="onSubmit"/)
  assert.match(source, /v-model="fields\.description"/)
  assert.match(source, /v-model="fields\.source"/)
  assert.match(source, /v-model="fields\.year"/)
  assert.match(source, /v-model="fields\.level"/)
  assert.match(source, /v-model="fields\.province"/)
  assert.match(source, /v-model="fields\.featureId"/)
  assert.match(source, /v-model="fields\.name"/)
  assert.match(source, /@drop\.prevent="onDrop"/)
  assert.match(source, /<details class="private-mode">/)
  assert.match(source, /提交编号/)
  assert.match(source, /receipt\.value = \{ id, publicRequested \}/)
  assert.match(source, /validateGuestContact\(contact\)/)
  assert.match(source, /submitClue\(\{/)
  assert.match(source, /contact: \{ username: contact\.username, email: contact\.email \}/)

  // 明确声明用户名公开、邮箱仅用于回复联系且不公开；不承诺邮件已发送
  assert.match(source, /用户名(会|与留言内容将)?公开展示/)
  assert.match(source, /邮箱仅用于回复联系，不在留言板公开/)
  assert.equal(/邮件已发送|已发送邮件|会发送邮件|发送邮件提醒|将发送邮件/.test(source), false)
  assert.equal(source.includes('邮件提醒已'), false)

  // 可访问性：状态播报、实时区域、拖放、键盘可用的原生控件
  assert.match(source, /aria-live="polite"/)
  assert.match(source, /role="status"/)
  assert.match(source, /role="alert"/)
  assert.match(source, /<label/)
  assert.match(source, /prefers-reduced-motion/)
})

test('Clues.vue：彻底移除账号、会话、登录门禁与假“我的提交”身份', () => {
  const source = readFileSync(`${ROOT}/src/views/Clues.vue`, 'utf8')

  // 负向断言：不存在任何登录/会话/账号/私人历史列表痕迹
  assert.equal(source.includes('/api/auth/session'), false)
  assert.equal(source.includes('fetchAuthSession'), false)
  assert.equal(source.includes('/login'), false)
  assert.equal(source.includes('loginHref'), false)
  assert.equal(source.includes('login-gate'), false)
  assert.equal(source.includes('sessionStatus'), false)
  assert.equal(source.includes('loadSession'), false)
  assert.equal(source.includes('expireSession'), false)
  assert.equal(source.includes('我的提交'), false)
  assert.equal(source.includes('historyItems'), false)
  assert.equal(source.includes('historyStatus'), false)
  assert.equal(source.includes('statusFilter'), false)
  assert.equal(source.includes('listClues'), false)
  assert.equal(source.includes('clueFileUrl'), false)
  assert.equal(source.includes('下载附件'), false)
  assert.equal(source.includes('fileUrl'), false)
  assert.equal(source.includes('v-html'), false)
  assert.equal(source.includes('localStorage'), false)
  assert.equal(source.includes('sessionStorage'), false)
  assert.equal(source.includes('item.email'), false)
  assert.equal(source.includes('sourceUrl'), false)

  // 正向断言：未登录即可直接渲染公开表单与公开列表；私密回执不指向任何列表或附件 URL
  const publicListIndex = source.indexOf('id="guestbook-title"')
  const composeIndex = source.indexOf('id="guestbook-compose-title"')
  const privateIndex = source.indexOf('<details class="private-mode">')
  assert.ok(publicListIndex > 0)
  assert.ok(composeIndex > 0)
  assert.ok(privateIndex > composeIndex)
  assert.equal(/v-if="!user"|v-else-if="!user"/.test(source), false)

  // 请求只通过合同内的两个提交函数发出
  assert.match(source, /submitPublicMessage\(\{[\s\S]*?username: check\.data\.username[\s\S]*?email: check\.data\.email[\s\S]*?body: check\.data\.body/)
  assert.match(source, /submitClue\(\{[\s\S]*?contact: \{ username: contact\.username, email: contact\.email \}/)

  // 回执说明私密不公开展示且不展示附件下载链接
  assert.match(source, /不会公开展示/)
  assert.match(source, /不提供私密记录列表或附件下载链接/)
})
