import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { parse, compileScript, compileTemplate, compileStyle } from '@vue/compiler-sfc'

import {
  ALLOWED_EXTENSIONS,
  FIELD_MAX,
  MAX_FILE_BYTES,
  buildFormData,
  buildLoginHref,
  cleanFileName,
  cleanText,
  createEmptyFields,
  createEmptyPublicFields,
  fileExtension,
  formatBytes,
  formatDate,
  hasFieldContent,
  levelLabel,
  normalizeClue,
  normalizeClueItems,
  normalizeLevel,
  normalizePublicClue,
  normalizePublicClueList,
  normalizeYear,
  parseMapContext,
  sanitizeErrorText,
  sanitizeFields,
  statusLabel,
  validateAttachment,
  validateClueForm,
  validatePublicFields,
  validatePublicMessage
} from './contract.js'
import {
  ClueApiError,
  clueFileUrl,
  fetchAuthSession,
  listClues,
  listPublicClues,
  submitClue,
  submitPublicMessage
} from './api.js'
import {
  DRAFT_PREFIX,
  clearDraft,
  draftStorageKey,
  forgetAllDrafts,
  forgetUserDrafts,
  identityKey,
  loadDraft,
  mapSceneKey,
  pruneOtherUserDrafts,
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

/* ---------- contract ---------- */

test('parseMapContext：读取地图 URL 五个关联字段', () => {
  const ctx = parseMapContext(
    '?year=2024&level=prefecture&province=370000&featureId=f-123&name=%E6%B5%8E%E5%8D%97%E5%B8%82'
  )
  assert.deepEqual(ctx, {
    year: '2024',
    level: 'prefecture',
    province: '370000',
    featureId: 'f-123',
    name: '济南市',
    hasContext: true
  })
})

test('parseMapContext：兼容层级别名、无效年份与 all 省份', () => {
  assert.equal(parseMapContext('?level=%E5%9C%B0%E7%BA%A7%E5%B8%82').level, 'prefecture')
  assert.equal(parseMapContext('?level=Province').level, 'province')
  assert.equal(parseMapContext('?level=county').level, 'county')
  assert.equal(parseMapContext('?level=UNKNOWN').level, '')
  assert.equal(parseMapContext('?year=2027').year, '')
  assert.equal(parseMapContext('?year=1948').year, '')
  assert.equal(parseMapContext('?year=abc').year, '')
  assert.equal(parseMapContext('?province=all').province, '')
  assert.equal(parseMapContext('').hasContext, false)
  assert.equal(parseMapContext('?foo=bar').hasContext, false)
  assert.equal(parseMapContext(new URLSearchParams('year=1949&featureId=x')).hasContext, true)
})

test('parseMapContext：控制字符与超长文本被清理', () => {
  const ctx = parseMapContext(`?name=${encodeURIComponent('济\u0000南\n市')}&featureId=${'x'.repeat(300)}`)
  assert.equal(ctx.name, '济 南 市')
  assert.equal(ctx.featureId.length, 160)
})

test('buildLoginHref：编码当前路径与地图参数，避免开放跳转', () => {
  const href = buildLoginHref({ pathname: '/clues/', search: '?year=2024&name=济南 市' })
  assert.equal(href, `/login/?returnTo=${encodeURIComponent('/clues/?year=2024&name=济南 市')}`)
  assert.equal(buildLoginHref({}), '/login/?returnTo=%2Fclues%2F')
  assert.equal(buildLoginHref({ pathname: 'clues', search: 'year=2024' }).startsWith('/login/?returnTo='), true)
  assert.equal(decodeURIComponent(buildLoginHref({ pathname: '//evil.example/x' }).split('returnTo=')[1]), '/evil.example/x')
  assert.equal(buildLoginHref({ pathname: '/clues/', search: '?a=1\u0000' }), '/login/?returnTo=%2Fclues%2F%3Fa%3D1')
})

test('cleanText / cleanFileName / normalizeLevel / normalizeYear', () => {
  assert.equal(cleanText('  a\u0000b\n c  '), 'a b c')
  assert.equal(cleanText('  第一行\r\n第二行  ', 0, { multiline: true }), '第一行\n第二行')
  assert.equal(cleanText(null), '')
  assert.equal(cleanText(12), '12')
  assert.equal(cleanFileName('C:\\Users\\a\\报告.PDF'), '报告.PDF')
  assert.equal(cleanFileName('../../secret.png'), 'secret.png')
  assert.equal(normalizeLevel('省级'), 'province')
  assert.equal(normalizeLevel('地级'), 'prefecture')
  assert.equal(normalizeLevel('县级'), 'county')
  assert.equal(normalizeYear('2026'), '2026')
  assert.equal(normalizeYear('1949'), '1949')
  assert.equal(normalizeYear('2027'), '')
  assert.equal(normalizeLevel(''), '')
  assert.equal(levelLabel('province'), '省级')
  assert.equal(statusLabel('pending'), '待审核')
  assert.equal(statusLabel('accepted'), '已采纳')
  assert.equal(statusLabel('rejected'), '未采纳')
  assert.equal(statusLabel('other'), '状态待确认')
})

test('validateAttachment：扩展名白名单与 16 MiB 上限', () => {
  for (const ext of ALLOWED_EXTENSIONS) {
    const file = new File(['x'], `sample.${ext}`, { type: 'application/octet-stream' })
    assert.equal(validateAttachment(file).ok, true, `.${ext} 应允许`)
  }
  assert.equal(validateAttachment(new File(['x'], 'PHOTO.JPEG')).ok, true)
  assert.equal(validateAttachment(new File(['x'], 'a.exe')).ok, false)
  assert.equal(validateAttachment(new File(['x'], 'a.txt')).ok, false)
  assert.equal(validateAttachment(new File(['x'], 'README')).ok, false)
  assert.equal(validateAttachment(new File(['x'], '.zip')).ok, false)
  assert.equal(validateAttachment(new File([], 'empty.pdf')).ok, false)
  assert.equal(validateAttachment(null).ok, false)

  const exact = { name: 'ok.zip', size: MAX_FILE_BYTES }
  assert.equal(validateAttachment(exact).ok, true, '恰好 16 MiB 应允许')
  const tooBig = validateAttachment({ name: 'big.zip', size: MAX_FILE_BYTES + 1 })
  assert.equal(tooBig.ok, false)
  assert.match(tooBig.message, /16 MiB/)
  assert.match(tooBig.message, /16 MB/)

  const badType = validateAttachment({ name: 'a.exe', size: 10 })
  assert.equal(badType.ok, false)
  assert.match(badType.message, /ZIP/)
  assert.equal(fileExtension('archive.tar.gz'), 'gz')
})

test('validateClueForm：描述必填与字段校验', () => {
  assert.equal(validateClueForm({}).ok, false)
  assert.equal(validateClueForm({}).errors.description, '请填写线索描述。')
  assert.equal(validateClueForm({ description: '   \n ' }).ok, false)
  assert.equal(validateClueForm({ description: 'x'.repeat(FIELD_MAX.description + 1) }).ok, false)

  const ok = validateClueForm({
    description: '  某地 2024 年撤县设区后仍显示旧名。  ',
    source: ' 地方志 ',
    year: '2024',
    level: 'prefecture',
    province: '370000',
    featureId: ' f-1 ',
    name: ' 济南市 '
  })
  assert.equal(ok.ok, true)
  assert.equal(ok.data.description, '某地 2024 年撤县设区后仍显示旧名。')
  assert.equal(ok.data.source, '地方志')
  assert.equal(ok.data.name, '济南市')
  assert.equal(ok.data.featureId, 'f-1')

  assert.equal(validateClueForm({ description: 'x', year: '2027' }).ok, false)
  assert.equal(validateClueForm({ description: 'x', year: '1948' }).ok, false)
  assert.equal(validateClueForm({ description: 'x', year: '20x4' }).ok, false)
  assert.match(validateClueForm({ description: 'x', year: '2027' }).errors.year, /1949–2026/)
  assert.equal(validateClueForm({ description: 'x', level: 'unknown' }).ok, false)
  assert.equal(validateClueForm({ description: 'x', level: '省级' }).data.level, 'province')
  assert.equal(validateClueForm({ description: 'x', source: 's'.repeat(FIELD_MAX.source + 1) }).ok, false)
  assert.equal(validateClueForm({ description: 'x', name: 'n'.repeat(FIELD_MAX.name + 1) }).ok, false)
})

test('buildFormData：必填、可选字段与单附件', () => {
  const fd = buildFormData(
    {
      description: ' 第一行\n第二行 ',
      source: '',
      year: '2024',
      level: '地级',
      province: '370000',
      featureId: '',
      name: '济南市'
    },
    new File(['hello'], 'evidence.pdf', { type: 'application/pdf' })
  )
  assert.equal(fd.get('description'), '第一行\n第二行')
  assert.equal(fd.get('year'), '2024')
  assert.equal(fd.get('level'), 'prefecture')
  assert.equal(fd.get('province'), '370000')
  assert.equal(fd.get('name'), '济南市')
  assert.equal(fd.has('source'), false)
  assert.equal(fd.has('featureId'), false)
  const file = fd.get('file')
  assert.equal(file.name, 'evidence.pdf')
  assert.equal(file.size, 5)

  const noFile = buildFormData({ description: '仅描述' }, null)
  assert.equal(noFile.has('file'), false)
  assert.equal(noFile.has('year'), false)
})

test('normalizeClue：响应白名单，丢弃内部字段', () => {
  const normalized = normalizeClue({
    id: 7,
    description: '  描述  ',
    source: '来源',
    year: 2024,
    level: 'county',
    province: '370000',
    featureId: 'f-1',
    name: '某县',
    createdAt: '2026-12-17T08:00:00Z',
    status: 'ACCEPTED',
    internalNote: '不要展示',
    reviewerId: 'secret',
    user: { id: 'u1' },
    file: {
      name: 'C:\\internal\\证据.pdf',
      size: 2048,
      path: '/secret/internal/证据.pdf',
      storageKey: 'abc'
    },
    reviewReason: ' 资料充分 '
  })
  assert.deepEqual(Object.keys(normalized).sort(), [
    'createdAt',
    'description',
    'featureId',
    'file',
    'id',
    'level',
    'name',
    'province',
    'reviewReason',
    'source',
    'status',
    'year'
  ])
  assert.equal(normalized.id, '7')
  assert.equal(normalized.status, 'accepted')
  assert.deepEqual(normalized.file, { name: '证据.pdf', size: 2048 })
  assert.equal(normalized.reviewReason, '资料充分')
  assert.equal(normalized.description, '描述')
  assert.equal(JSON.stringify(normalized).includes('internal'), false)
  assert.equal(JSON.stringify(normalized).includes('secret'), false)

  assert.equal(normalizeClue({ description: '缺 id' }), null)
  assert.equal(normalizeClue(null), null)
  assert.equal(normalizeClue([]), null)
  assert.equal(normalizeClue({ id: 'x', status: 'weird' }).status, 'unknown')
  assert.equal(normalizeClue({ id: 'x', file: { name: 'a.pdf', size: -1 } }).file.size, 0)
  assert.equal(normalizeClue({ id: 'x', file: null }).file, null)
  assert.equal(normalizeClue({ id: 'x', file: 'bad' }).file, null)
})

test('normalizeClueItems 与 sanitizeFields / hasFieldContent', () => {
  assert.equal(normalizeClueItems({ items: 'bad' }), null)
  assert.equal(normalizeClueItems(null), null)
  assert.equal(normalizeClueItems({ items: [{ id: 'a' }, { no: 'id' }] }).length, 1)
  assert.deepEqual(normalizeClueItems({ items: [] }), [])

  const fields = sanitizeFields({
    description: ' 描述 ',
    source: ' 来源 ',
    level: '市级',
    fileName: 'ignored.pdf',
    extra: 'x'
  })
  assert.deepEqual(Object.keys(fields).sort(), [
    'description',
    'featureId',
    'level',
    'name',
    'province',
    'source',
    'year'
  ])
  assert.equal(fields.level, 'prefecture')
  assert.equal(fields.description, '描述')
  assert.equal('fileName' in fields, false)
  assert.equal(hasFieldContent(createEmptyFields()), false)
  assert.equal(hasFieldContent({ name: 'x' }), true)
})

test('formatBytes / formatDate / sanitizeErrorText', () => {
  assert.equal(formatBytes(0), '0 B')
  assert.equal(formatBytes(1023), '1023 B')
  assert.equal(formatBytes(1024), '1 KB')
  assert.equal(formatBytes(1536), '1.5 KB')
  assert.equal(formatBytes(1048576), '1 MB')
  assert.equal(formatBytes(MAX_FILE_BYTES), '16 MB')
  assert.equal(formatBytes(-1), '—')
  assert.equal(formatBytes('x'), '—')

  assert.match(formatDate('2026-12-17T08:05:00Z'), /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/)
  assert.equal(formatDate('not-a-date'), 'not-a-date')
  assert.equal(formatDate(''), '—')

  assert.equal(sanitizeErrorText('  第一行\n第二行\u0000  '), '第一行 第二行')
  assert.equal(sanitizeErrorText('', '默认'), '默认')
  assert.equal(sanitizeErrorText('x'.repeat(500)).length, 300)
})

/* ---------- draft ---------- */

test('draft：按登录身份与地图场景隔离，仅保存文本字段', () => {
  const storage = new MemoryStorage()
  const userA = { id: 'user-a', name: '甲' }
  const userB = { id: 'user-b', name: '乙' }
  const sceneA = parseMapContext('?year=2024&level=prefecture&province=370000&featureId=f-1&name=%E6%B5%8E%E5%8D%97%E5%B8%82')
  const sceneB = parseMapContext('?year=2024&level=prefecture&province=370000&featureId=f-2&name=%E9%9D%92%E5%B2%9B%E5%B8%82')
  const general = parseMapContext('')

  assert.equal(identityKey(null), '')
  assert.equal(identityKey({ name: '无 id' }), '')
  assert.ok(identityKey(userA))
  assert.notEqual(identityKey(userA), identityKey(userB))
  assert.equal(draftStorageKey(null, sceneA), '')
  assert.equal(draftStorageKey(userA, sceneA), `${DRAFT_PREFIX}:${identityKey(userA)}:${mapSceneKey(sceneA)}`)
  assert.notEqual(draftStorageKey(userA, sceneA), draftStorageKey(userB, sceneA))
  assert.notEqual(draftStorageKey(userA, sceneA), draftStorageKey(userA, sceneB))
  assert.notEqual(draftStorageKey(userA, sceneA), draftStorageKey(userA, general))
  assert.equal(mapSceneKey(parseMapContext('')), 'general')

  const fields = {
    ...createEmptyFields(),
    description: ' 草稿描述 ',
    source: ' 来源 ',
    year: '2024',
    level: '地级',
    province: '370000',
    featureId: 'f-1',
    name: '济南市',
    secret: '不应保存',
    attachment: { name: 'secret.pdf', size: 100 },
    file: { name: 'secret.pdf', size: 100 }
  }
  assert.equal(saveDraft(userA, sceneA, fields, storage), true)
  const key = draftStorageKey(userA, sceneA)
  const raw = JSON.parse(storage.getItem(key))
  assert.equal(raw.version, 2)
  assert.equal(raw.secret, undefined)
  assert.equal(raw.file, undefined)
  assert.equal(raw.attachment, undefined)
  assert.equal(JSON.stringify(raw).includes('secret.pdf'), false)
  assert.equal(raw.level, 'prefecture')
  assert.equal(raw.description, '草稿描述')
  assert.deepEqual(loadDraft(userA, sceneA, storage), sanitizeFields(fields))

  assert.equal(saveDraft(userA, sceneA, createEmptyFields(), storage), true)
  assert.equal(storage.getItem(key), null)
  assert.equal(loadDraft(userA, sceneA, storage), null)

  assert.equal(saveDraft(userA, sceneA, { description: 'x' }, storage), true)
  assert.equal(clearDraft(userA, sceneA, storage), true)
  assert.equal(loadDraft(userA, sceneA, storage), null)
})

test('draft 跨账号回归：A 退出后 B 与切换地图场景均读不到 A 的私有线索与来源', () => {
  const storage = new MemoryStorage()
  const userA = { id: 'user-a', name: '甲' }
  const userB = { id: 'user-b', name: '乙' }
  const sceneA = parseMapContext('?year=2024&level=county&province=370000&featureId=f-1&name=A%E5%8E%BF')
  const sceneB = parseMapContext('?year=2024&level=county&province=370000&featureId=f-2&name=B%E5%8E%BF')

  assert.equal(
    saveDraft(userA, sceneA, { description: 'A 的私有线索', source: 'A 的内部来源' }, storage),
    true
  )
  // 未确认登录（user=null）不读取、不写入任何人的草稿
  assert.equal(loadDraft(null, sceneA, storage), null)
  assert.equal(saveDraft(null, sceneA, { description: '匿名写入' }, storage), false)
  assert.equal(storage.length, 1)

  // 同一地图场景下，B 看不到 A 的草稿
  assert.equal(loadDraft(userB, sceneA, storage), null)
  // 同一账号不同地图场景也隔离
  assert.equal(loadDraft(userA, sceneB, storage), null)
  assert.equal(loadDraft(userA, parseMapContext(''), storage), null)

  // B 登录后写入自己的草稿，A 的仍与自己键隔离
  assert.equal(saveDraft(userB, sceneA, { description: 'B 的线索', source: 'B 的来源' }, storage), true)
  assert.equal(loadDraft(userA, sceneA, storage).description, 'A 的私有线索')
  assert.equal(loadDraft(userA, sceneA, storage).source, 'A 的内部来源')
  assert.equal(loadDraft(userB, sceneA, storage).description, 'B 的线索')

  // 确认 B 登录时清理同标签页内其他账号草稿，只保留 B 的
  assert.equal(pruneOtherUserDrafts(userB, storage), 1)
  assert.equal(loadDraft(userA, sceneA, storage), null)
  assert.equal(loadDraft(userB, sceneA, storage).description, 'B 的线索')
  assert.equal(storage.length, 1)

  // 指定账号清理（账号切换）与退出登录全清
  assert.equal(saveDraft(userA, sceneA, { description: 'A 再次登录的草稿' }, storage), true)
  assert.equal(forgetUserDrafts(userA, storage), 1)
  assert.equal(loadDraft(userA, sceneA, storage), null)
  assert.equal(loadDraft(userB, sceneA, storage).description, 'B 的线索')
  assert.equal(forgetAllDrafts(storage), 1)
  assert.equal(loadDraft(userB, sceneA, storage), null)
  assert.equal(storage.length, 0)
})

test('draft：异常数据与存储异常容错', () => {
  const user = { id: 'user-a' }
  const ctx = parseMapContext('?year=2024')
  const key = draftStorageKey(user, ctx)
  assert.equal(loadDraft(user, ctx, new MemoryStorage({ [key]: '{bad json' })), null)
  assert.equal(loadDraft(user, ctx, new MemoryStorage({ [key]: JSON.stringify({ version: 1, description: 'x' }) })), null)
  assert.equal(loadDraft(user, ctx, new MemoryStorage({ [key]: JSON.stringify({ version: 2, description: '   ' }) })), null)
  assert.equal(loadDraft(user, ctx, null), null)
  assert.equal(saveDraft(user, ctx, { description: 'x' }, null), false)

  const throwing = {
    get length() {
      return 1
    },
    key() {
      throw new Error('blocked')
    },
    getItem() {
      throw new Error('blocked')
    },
    setItem() {
      throw new Error('blocked')
    },
    removeItem() {
      throw new Error('blocked')
    }
  }
  assert.equal(loadDraft(user, ctx, throwing), null)
  assert.equal(saveDraft(user, ctx, { description: 'x' }, throwing), false)
  assert.equal(clearDraft(user, ctx, throwing), false)
  assert.equal(forgetAllDrafts(throwing), 0)
  assert.equal(pruneOtherUserDrafts(user, throwing), 0)
})

/* ---------- api ---------- */

test('fetchAuthSession：已登录只保留 user.id/name 与 providers 布尔值', async () => {
  const fetchImpl = mockFetch(() =>
    jsonResponse({
      user: { id: 'u1', name: '张三', email: 'hide@example.com', role: 'admin' },
      providers: { email: true, github: false, secret: true },
      internal: 'drop'
    })
  )
  const session = await fetchAuthSession({ fetchImpl })
  assert.deepEqual(session, {
    user: { id: 'u1', name: '张三' },
    providers: { email: true, github: false }
  })
  assert.equal(fetchImpl.calls[0].url, '/api/auth/session')
  assert.equal(fetchImpl.calls[0].options.method, 'GET')
  assert.equal(fetchImpl.calls[0].options.credentials, 'same-origin')
  assert.equal(fetchImpl.calls[0].options.cache, 'no-store')
  assert.equal(JSON.stringify(session).includes('hide@example.com'), false)
  assert.equal(JSON.stringify(session).includes('internal'), false)
})

test('fetchAuthSession：未登录、401、格式异常、网络错误', async () => {
  const loggedOut = await fetchAuthSession({
    fetchImpl: mockFetch(() => jsonResponse({ user: null, providers: { email: true, github: true } }))
  })
  assert.deepEqual(loggedOut, { user: null, providers: { email: true, github: true } })

  const unauthorized = await fetchAuthSession({ fetchImpl: mockFetch(() => jsonResponse({}, 401)) })
  assert.deepEqual(unauthorized, { user: null, providers: { email: false, github: false } })

  const badShape = await fetchAuthSession({ fetchImpl: mockFetch(() => jsonResponse({ user: 'x' })) })
    .then(() => null)
    .catch(error => error)
  assert.equal(badShape instanceof ClueApiError, true)
  assert.equal(badShape.kind, 'invalid')

  const badJson = await fetchAuthSession({ fetchImpl: mockFetch(() => jsonResponse('<html>', 200)) })
    .then(() => null)
    .catch(error => error)
  assert.equal(badJson.kind, 'invalid')

  const serverError = await fetchAuthSession({
    fetchImpl: mockFetch(() => jsonResponse({ error: '内部错误\n at secret.js:1' }, 500))
  })
    .then(() => null)
    .catch(error => error)
  assert.equal(serverError.message, '内部错误 at secret.js:1')
  assert.equal(serverError.status, 500)

  const network = await fetchAuthSession({
    fetchImpl: async () => {
      throw new TypeError('network down')
    }
  })
    .then(() => null)
    .catch(error => error)
  assert.equal(network.kind, 'network')

  const providersNonBoolean = await fetchAuthSession({
    fetchImpl: mockFetch(() => jsonResponse({ user: null, providers: { email: 'true', github: 1 } }))
  })
  assert.deepEqual(providersNonBoolean.providers, { email: false, github: false })
})

test('listClues：归一化 items、过滤内部字段与错误处理', async () => {
  const fetchImpl = mockFetch(() =>
    jsonResponse({
      items: [
        {
          id: 'c1',
          description: ' 描述 ',
          status: 'rejected',
          reviewReason: ' 证据不足 ',
          createdAt: '2026-12-17T08:00:00Z',
          file: { name: 'a.pdf', size: 100, storageKey: 'k' },
          userId: 'u1'
        },
        { noId: true }
      ],
      internalTotal: 99
    })
  )
  const items = await listClues({ fetchImpl })
  assert.equal(items.length, 1)
  assert.equal(items[0].id, 'c1')
  assert.equal(items[0].description, '描述')
  assert.equal(items[0].status, 'rejected')
  assert.equal(items[0].reviewReason, '证据不足')
  assert.deepEqual(items[0].file, { name: 'a.pdf', size: 100 })
  assert.equal(JSON.stringify(items).includes('storageKey'), false)
  assert.equal(JSON.stringify(items).includes('userId'), false)
  assert.equal(fetchImpl.calls[0].options.method, 'GET')
  assert.equal(fetchImpl.calls[0].options.credentials, 'same-origin')

  const err = await listClues({
    fetchImpl: mockFetch(() => jsonResponse({ error: '请先登录' }, 401))
  })
    .then(() => null)
    .catch(error => error)
  assert.equal(err.kind, 'auth')
  assert.equal(err.status, 401)
  assert.equal(err.message, '请先登录')

  const invalid = await listClues({ fetchImpl: mockFetch(() => jsonResponse({ nope: true })) })
    .then(() => null)
    .catch(error => error)
  assert.equal(invalid.kind, 'invalid')

  const badJson = await listClues({ fetchImpl: mockFetch(() => jsonResponse('oops')) })
    .then(() => null)
    .catch(error => error)
  assert.equal(badJson.kind, 'invalid')
})

test('submitClue：发送 multipart，成功仅返回 id', async () => {
  const fetchImpl = mockFetch(() => jsonResponse({ id: 'clue-1', internal: 'drop', userId: 'u1' }, 201))
  const file = new File(['evidence'], '证据.pdf', { type: 'application/pdf' })
  const result = await submitClue({
    fields: {
      description: '  描述内容  ',
      source: '地方志',
      year: '2024',
      level: 'county',
      province: '370000',
      featureId: 'f-1',
      name: '某县'
    },
    file,
    fetchImpl
  })
  assert.deepEqual(result, { id: 'clue-1' })
  assert.equal(fetchImpl.calls.length, 1)
  const { url, options } = fetchImpl.calls[0]
  assert.equal(url, '/api/clues')
  assert.equal(options.method, 'POST')
  assert.equal(options.credentials, 'same-origin')
  assert.equal(options.headers.Accept, 'application/json')
  assert.equal('Content-Type' in options.headers, false)
  assert.equal(options.body instanceof FormData, true)
  assert.equal(options.body.get('description'), '描述内容')
  assert.equal(options.body.get('source'), '地方志')
  assert.equal(options.body.get('year'), '2024')
  assert.equal(options.body.get('level'), 'county')
  assert.equal(options.body.get('province'), '370000')
  assert.equal(options.body.get('featureId'), 'f-1')
  assert.equal(options.body.get('name'), '某县')
  const sentFile = options.body.get('file')
  assert.equal(sentFile.name, '证据.pdf')
  assert.equal(sentFile.size, 8)
})

test('submitClue：校验失败不发请求；错误类型与上限提示', async () => {
  const fetchImpl = mockFetch(() => jsonResponse({ id: 'x' }))
  const invalid = await submitClue({ fields: { description: '  ' }, fetchImpl })
    .then(() => null)
    .catch(error => error)
  assert.equal(invalid instanceof ClueApiError, true)
  assert.equal(invalid.kind, 'validation')
  assert.equal(fetchImpl.calls.length, 0)

  const badFile = await submitClue({
    fields: { description: '描述' },
    file: { name: 'big.zip', size: MAX_FILE_BYTES + 1 },
    fetchImpl
  })
    .then(() => null)
    .catch(error => error)
  assert.equal(badFile.kind, 'validation')
  assert.match(badFile.message, /16 MiB/)
  assert.equal(fetchImpl.calls.length, 0)

  const authError = await submitClue({
    fields: { description: '描述' },
    fetchImpl: mockFetch(() => jsonResponse({ error: '登录已过期' }, 401))
  })
    .then(() => null)
    .catch(error => error)
  assert.equal(authError.kind, 'auth')
  assert.equal(authError.status, 401)
  assert.equal(authError.message, '登录已过期')

  const tooLarge = await submitClue({
    fields: { description: '描述' },
    fetchImpl: mockFetch(() => jsonResponse('', 413))
  })
    .then(() => null)
    .catch(error => error)
  assert.equal(tooLarge.status, 413)
  assert.match(tooLarge.message, /16 MiB/)

  const invalidResult = await submitClue({
    fields: { description: '描述' },
    fetchImpl: mockFetch(() => jsonResponse({ id: '' }))
  })
    .then(() => null)
    .catch(error => error)
  assert.equal(invalidResult.kind, 'invalid')

  const network = await submitClue({
    fields: { description: '描述' },
    fetchImpl: async () => {
      throw new TypeError('offline')
    }
  })
    .then(() => null)
    .catch(error => error)
  assert.equal(network.kind, 'network')

  const aborted = await submitClue({
    fields: { description: '描述' },
    fetchImpl: async () => {
      const error = new Error('aborted')
      error.name = 'AbortError'
      throw error
    }
  })
    .then(() => null)
    .catch(error => error)
  assert.equal(aborted.name, 'AbortError')
})

test('clueFileUrl：附件地址对 id 进行编码', () => {
  assert.equal(clueFileUrl('abc'), '/api/clues/abc/file')
  assert.equal(clueFileUrl('a/b c'), '/api/clues/a%2Fb%20c/file')
  assert.equal(clueFileUrl(''), '')
  assert.equal(clueFileUrl(null), '')
})

/* ---------- 公开线索契约与匿名列表 ---------- */

test('validatePublicMessage：公开留言正文必填、昵称可选并清理文本', () => {
  assert.equal(validatePublicMessage({}).ok, false)
  assert.equal(validatePublicMessage({ body: '  ' }).ok, false)
  assert.equal(validatePublicMessage({ body: 'x'.repeat(5001) }).ok, false)
  assert.equal(validatePublicMessage({ body: '合法', author: 'y'.repeat(121) }).ok, false)
  const ok = validatePublicMessage({ body: ' 合成留言\n第二行 ', author: ' 合成昵称 ' })
  assert.equal(ok.ok, true)
  assert.deepEqual(ok.data, { body: '合成留言\n第二行', author: '合成昵称' })
  const anon = validatePublicMessage({ body: '仅正文' })
  assert.equal(anon.ok, true)
  assert.equal(anon.data.author, '')
})

test('submitPublicMessage：POST JSON 公开留言，成功仅返回 sourceKey', async () => {
  const fetchImpl = mockFetch(() => jsonResponse({ sourceKey: 'message:syn-1', id: 'drop' }, 201))
  const result = await submitPublicMessage({
    body: ' 合成留言 ', author: ' 合成昵称 ', fetchImpl
  })
  assert.deepEqual(result, { sourceKey: 'message:syn-1' })
  assert.equal(fetchImpl.calls.length, 1)
  const { url, options } = fetchImpl.calls[0]
  assert.equal(url, '/api/clues/public')
  assert.equal(options.method, 'POST')
  assert.equal(options.credentials, 'same-origin')
  assert.equal(options.cache, 'no-store')
  assert.equal(options.headers['Content-Type'], 'application/json')
  assert.deepEqual(JSON.parse(options.body), { body: '合成留言', author: '合成昵称' })

  const invalidFetch = mockFetch(() => jsonResponse({}))
  const invalid = await submitPublicMessage({ body: ' ', fetchImpl: invalidFetch })
    .then(() => null).catch(error => error)
  assert.equal(invalid.kind, 'validation')
  assert.equal(invalidFetch.calls.length, 0)

  const authError = await submitPublicMessage({
    body: '合法', fetchImpl: mockFetch(() => jsonResponse({ error: '请先登录' }, 401))
  }).then(() => null).catch(error => error)
  assert.equal(authError.kind, 'auth')
  assert.equal(authError.status, 401)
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

test('buildFormData：仅主动公开时发送 publicRelease 与公开字段', () => {
  const plain = buildFormData({ description: '仅私有' }, null)
  assert.equal(plain.has('publicRelease'), false)
  assert.equal(plain.has('publicBody'), false)

  const published = buildFormData(
    { description: '私有描述' },
    null,
    {
      release: true,
      publicBody: ' 公开正文 ',
      publicAuthor: ' 署名 ',
      publicTime: ' 2024年 ',
      publicSource: ' 来源 '
    }
  )
  assert.equal(published.get('description'), '私有描述')
  assert.equal(published.get('publicRelease'), '1')
  assert.equal(published.get('publicBody'), '公开正文')
  assert.equal(published.get('publicAuthor'), '署名')
  assert.equal(published.get('publicTime'), '2024年')
  assert.equal(published.get('publicSource'), '来源')
})

test('normalizePublicClue：匿名公开投影白名单，丢弃内部字段与附件信息', () => {
  const item = normalizePublicClue({
    sourceKey: ' legacy:syn-1 ',
    body: ' 合成正文 ',
    author: ' 合成署名 ',
    time: ' 2024年 ',
    source: ' 合成来源 ',
    sourceUrl: ' https://example.invalid/a ',
    parentSourceKey: ' legacy:syn-0 ',
    owner: 'private-owner',
    status: 'accepted',
    file: { name: 'secret.pdf' },
    reviewReason: 'internal'
  })
  assert.deepEqual(Object.keys(item).sort(), [
    'author', 'body', 'parentSourceKey', 'source', 'sourceKey', 'time'
  ])
  assert.equal(item.author, '合成署名')
  assert.equal('sourceUrl' in item, false)
  assert.equal(JSON.stringify(item).includes('example.invalid'), false)
  assert.equal(item.parentSourceKey, 'legacy:syn-0')
  assert.equal(JSON.stringify(item).includes('private-owner'), false)
  assert.equal(JSON.stringify(item).includes('secret.pdf'), false)
  assert.equal(normalizePublicClue({ sourceKey: 'x' }), null)
  assert.equal(normalizePublicClue({ body: 'x' }), null)
  assert.equal(normalizePublicClue(null), null)

  assert.deepEqual(normalizePublicClueList({ items: [], nextOffset: null }), { items: [], nextOffset: null })
  assert.equal(normalizePublicClueList({ items: [], nextOffset: -1 }), null)
  assert.equal(normalizePublicClueList({ items: 'bad' }), null)
})

test('listPublicClues：匿名 GET 公开列表支持分页并归一化白名单', async () => {
  const fetchImpl = mockFetch(() => jsonResponse({
    items: [{
      sourceKey: 'legacy:syn-1',
      body: '合成正文',
      author: '合成署名',
      time: '2024年',
      source: '合成来源',
      sourceUrl: 'https://example.invalid/a',
      parentSourceKey: null,
      owner: 'must-drop'
    }],
    nextOffset: 20
  }))
  const result = await listPublicClues({ limit: 20, offset: 0, fetchImpl })
  assert.equal(fetchImpl.calls.length, 1)
  const { url, options } = fetchImpl.calls[0]
  assert.equal(url, '/api/clues/public?limit=20&offset=0')
  assert.equal(options.method, 'GET')
  assert.equal(options.credentials, 'omit')
  assert.equal(options.cache, 'no-store')
  assert.equal(result.nextOffset, 20)
  assert.equal(result.items.length, 1)
  assert.equal('owner' in result.items[0], false)
  assert.equal('sourceUrl' in result.items[0], false)

  const threadedFetch = mockFetch(() => jsonResponse({
    items: [{
      sourceKey: 'legacy:syn-parent',
      body: '合成父正文',
      author: '合成署名',
      time: '2024年',
      source: '合成来源',
      parentSourceKey: null
    }],
    nextOffset: 1
  }))
  const threaded = await listPublicClues({ limit: 20, offset: 0, threads: true, fetchImpl: threadedFetch })
  assert.equal(threadedFetch.calls.length, 1)
  assert.equal(threadedFetch.calls[0].url, '/api/clues/public?limit=20&offset=0&threads=1')
  assert.equal(threadedFetch.calls[0].options.credentials, 'omit')
  assert.equal(threaded.nextOffset, 1)
  assert.equal('sourceUrl' in threaded.items[0], false)

  const invalid = await listPublicClues({ limit: 101, fetchImpl })
    .then(() => null)
    .catch(error => error)
  assert.equal(invalid.kind, 'validation')
  assert.equal(fetchImpl.calls.length, 1)
})

test('submitClue：公开字段随 multipart 提交，缺少公开正文时不发请求', async () => {
  const fetchImpl = mockFetch(() => jsonResponse({ id: 'clue-2' }, 201))
  await submitClue({
    fields: { description: '私有描述' },
    publicFields: {
      release: true,
      publicBody: ' 合成公开正文 ',
      publicAuthor: ' 合成署名 ',
      publicTime: ' 2024年 ',
      publicSource: ' 合成来源 '
    },
    fetchImpl
  })
  const form = fetchImpl.calls[0].options.body
  assert.equal(form.get('publicRelease'), '1')
  assert.equal(form.get('publicBody'), '合成公开正文')
  assert.equal(form.get('publicAuthor'), '合成署名')
  assert.equal(form.get('publicTime'), '2024年')
  assert.equal(form.get('publicSource'), '合成来源')

  const badFetch = mockFetch(() => jsonResponse({ id: 'x' }))
  const invalid = await submitClue({
    fields: { description: '私有描述' },
    publicFields: { release: true, publicBody: ' ' },
    fetchImpl: badFetch
  }).then(() => null).catch(error => error)
  assert.equal(invalid.kind, 'validation')
  assert.equal(badFetch.calls.length, 0)
})

/* ---------- SFC 编译冒烟 ---------- */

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

  assert.match(source, /\/api\/auth\/session/)
  assert.match(source, /\/login\/\?returnTo=/)
  assert.match(source, /aria-live/)
  assert.match(source, /@drop\.prevent/)
})

/* ---------- 隐私与隔离静态审查 ---------- */

test('draft.js 只使用按身份与地图场景隔离的 sessionStorage，不接触 localStorage', () => {
  const draftSource = readFileSync(`${ROOT}/src/clues/draft.js`, 'utf8')
  assert.match(draftSource, /window\.sessionStorage/)
  assert.doesNotMatch(draftSource, /localStorage/i)
  assert.match(draftSource, /draftStorageKey/)
  assert.match(draftSource, /pruneOtherUserDrafts/)
})

test('Clues.vue 不在确认登录前读取草稿，也不使用 localStorage', () => {
  const source = readFileSync(`${ROOT}/src/views/Clues.vue`, 'utf8')
  assert.doesNotMatch(source, /localStorage/i)
  assert.equal(source.includes('restoredDraft'), false)
  assert.equal(source.includes('const restoredDraft'), false)
  const hydrateIndex = source.indexOf('function hydrateForUser')
  const loadIndex = source.indexOf('loadDraft(account')
  assert.ok(hydrateIndex >= 0, '应存在登录后草稿恢复函数')
  assert.ok(loadIndex > hydrateIndex, 'loadDraft 只能在确认登录后的 hydrateForUser 中调用')
  assert.equal(source.includes('historyNeedsLogin'), false)
  assert.equal(source.includes('authExpired'), false)
})

/* ---------- 回归：草稿来源分隔、未配置提示、审核与附件安全 ---------- */

test('draft 分隔回归：查询参数与固定可见 ID 各自独立，未知参数不混入草稿键', () => {
  const user = { id: 'u-1', name: '甲' }
  const otherUser = { id: 'u-2', name: '乙' }
  const base = parseMapContext(
    '?year=2024&level=county&province=370000&featureId=f-1&name=%E7%94%B2%E5%8E%BF'
  )
  const otherFeature = parseMapContext(
    '?year=2024&level=county&province=370000&featureId=f-2&name=%E7%94%B2%E5%8E%BF'
  )
  const otherYear = parseMapContext(
    '?year=2025&level=county&province=370000&featureId=f-1&name=%E7%94%B2%E5%8E%BF'
  )
  const otherLevel = parseMapContext(
    '?year=2024&level=prefecture&province=370000&featureId=f-1&name=%E7%94%B2%E5%8E%BF'
  )
  const otherProvince = parseMapContext(
    '?year=2024&level=county&province=110000&featureId=f-1&name=%E7%94%B2%E5%8E%BF'
  )
  const otherName = parseMapContext(
    '?year=2024&level=county&province=370000&featureId=f-1&name=%E4%B9%99%E5%8E%BF'
  )
  const noFixedId = parseMapContext(
    '?year=2024&level=county&province=370000&name=%E7%94%B2%E5%8E%BF'
  )
  const withUnknown = parseMapContext(
    '?year=2024&level=county&province=370000&featureId=f-1&name=%E7%94%B2%E5%8E%BF&id=visible-9&source=query'
  )

  assert.deepEqual(withUnknown, base, '未知查询参数（含固定可见 ID 干扰项）不应进入场景对象')
  assert.equal(withUnknown.hasContext, true)
  const baseKey = draftStorageKey(user, base)
  assert.notEqual(baseKey, draftStorageKey(user, otherFeature), '固定可见 ID 必须参与分隔')
  assert.notEqual(baseKey, draftStorageKey(user, otherYear), '年份查询参数必须参与分隔')
  assert.notEqual(baseKey, draftStorageKey(user, otherLevel), '层级查询参数必须参与分隔')
  assert.notEqual(baseKey, draftStorageKey(user, otherProvince), '省份查询参数必须参与分隔')
  assert.notEqual(baseKey, draftStorageKey(user, otherName), '地名查询参数必须参与分隔')
  assert.notEqual(baseKey, draftStorageKey(user, noFixedId), '无固定 ID 场景须与有 ID 场景分隔')
  assert.notEqual(baseKey, draftStorageKey(otherUser, base), '账号身份必须与地图场景分隔')
  assert.equal(
    draftStorageKey(user, withUnknown),
    baseKey,
    '相同已知字段应得到相同草稿键'
  )

  const storage = new MemoryStorage()
  assert.equal(
    saveDraft(user, base, { description: '固定 ID 私有草稿', source: '查询参数来源' }, storage),
    true
  )
  assert.equal(loadDraft(user, otherFeature, storage), null)
  assert.equal(loadDraft(user, otherName, storage), null)
  assert.equal(loadDraft(otherUser, base, storage), null)
  assert.equal(loadDraft(user, base, storage).description, '固定 ID 私有草稿')
})

test('clues API：503 归类为未配置，并说明公开功能仍可用', async () => {
  const fromSession = await fetchAuthSession({
    fetchImpl: mockFetch(() => jsonResponse('', 503))
  }).then(() => null).catch(error => error)
  assert.equal(fromSession instanceof ClueApiError, true)
  assert.equal(fromSession.status, 503)
  assert.equal(fromSession.kind, 'unconfigured')
  assert.match(fromSession.message, /公开地图、数据查询与下载无需登录仍可使用/)

  const fromList = await listClues({
    fetchImpl: mockFetch(() => jsonResponse({ error: '线索服务尚未配置' }, 503))
  }).then(() => null).catch(error => error)
  assert.equal(fromList.status, 503)
  assert.equal(fromList.kind, 'unconfigured')
})

test('Clues.vue：未配置说明可用操作、返回地图与仅登录后显示私人线索', () => {
  const source = readFileSync(`${ROOT}/src/views/Clues.vue`, 'utf8')
  assert.match(source, /sessionStatus === 'unconfigured'/)
  assert.match(source, /<h2>登录与线索服务尚未配置<\/h2>/)
  assert.match(source, /可用操作：公开地图、数据查询与下载无需登录，可照常使用/)
  assert.match(source, /返回地图/)
  assert.match(source, /\/atlas\/\?/)
  assert.match(source, /function refreshHistory/)
  assert.match(source, /@click="refreshHistory"/)
  assert.match(source, /fetchAuthSession\(\)[\s\S]*?session\.user\.id !== currentUser\.id/)

  // 登录门禁先于工作区出现，私人提交记录只位于登录后的工作区。
  const gateIndex = source.indexOf('class="login-gate"')
  const workspaceIndex = source.indexOf('class="clues-workspace"')
  const historyIndex = source.indexOf('id="clue-history-title"')
  assert.ok(gateIndex > 0 && workspaceIndex > gateIndex, '登录门禁应先于工作区')
  assert.ok(historyIndex > workspaceIndex, '私人记录只在登录后的工作区内渲染')
  assert.match(source.slice(0, gateIndex), /v-else-if="!user"/)
  assert.doesNotMatch(source, /historyItems\.value\s*=\s*\[[\s\S]*?\]\s*(\n|;)?\s*loadHistory/)
})

test('Clues.vue：R3 极简留言页公开优先，私有模式收起且仅安全文本展示', () => {
  const source = readFileSync(`${ROOT}/src/views/Clues.vue`, 'utf8')
  assert.match(source, /<h1>留言<\/h1>/)
  assert.match(source, /留言公开显示/)
  assert.match(source, /id="guestbook-title"/)
  assert.match(source, /id="guestbook-author"/)
  assert.match(source, /id="guestbook-body"/)
  assert.match(source, /v-model="messageForm\.author"/)
  assert.match(source, /v-model="messageForm\.body"/)
  assert.match(source, /@submit\.prevent="onPublicSubmit"/)
  assert.match(source, /@click="loadPublicClues\(\)"/)
  assert.match(source, /loadPublicClues\(\)[\s\S]*?loadSession\(\)/)
  assert.match(source, /<details class="private-mode">/)
  assert.match(source, /listClues/)
  assert.match(source, /@click="refreshHistory"/)
  // Old verbose header/privacy copy is gone; private mode is collapsed/optional.
  assert.equal(source.includes('隐私与使用说明'), false)
  assert.equal(source.includes('线索审核、公开范围与隐私'), false)
  assert.equal(source.includes('历史私有线索（即使状态为已采纳）仍按原说明不公开展示'), false)

  // Public list precedes login gate and workspace; private history stays in workspace.
  const publicIndex = source.indexOf('id="guestbook-title"')
  const gateIndex = source.indexOf('class="login-gate"')
  const composeIndex = source.indexOf('id="guestbook-compose-title"')
  const workspaceIndex = source.indexOf('class="clues-workspace"')
  const historyIndex = source.indexOf('id="clue-history-title"')
  assert.ok(publicIndex > 0 && gateIndex > publicIndex, '公开列表应在登录门禁之前匿名可见')
  assert.ok(composeIndex > publicIndex, '简短发布表单在公开列表之后')
  assert.ok(workspaceIndex > gateIndex && historyIndex > workspaceIndex, '旧私有列表保留在工作区内')
  const threadSource = readFileSync(`${ROOT}/src/clues/PublicClueThread.vue`, 'utf8')
  assert.match(threadSource, /<p class="public-clue-card__body">/)
  assert.match(threadSource, /segment\.type === 'link'/)
  assert.match(threadSource, /\{\{ segment\.text \}\}/)
  assert.match(threadSource, /\{\{ item\.author \|\| '匿名' \}\}/)
  assert.match(threadSource, /<details v-if="item\.replies && item\.replies\.length" class="public-clue-replies">/)
  assert.match(threadSource, /<summary class="public-clue-replies__summary">\{\{ item\.replyCount \}\} 条回复<\/summary>/)
  assert.match(threadSource, /<PublicClueThread v-for="reply in item\.replies"/)
  assert.equal(threadSource.includes('sourceUrl'), false)
  assert.equal(threadSource.includes('原链接'), false)
  assert.equal(threadSource.includes('查看原链接'), false)
  assert.equal(threadSource.includes('v-html'), false)
  assert.match(source, /PublicClueThread/)
  assert.match(source, /publicThreadTree/)
  assert.match(source, /threads: true/)
  assert.match(source, /publicNextOffset\.value \?\? 0/)
  assert.equal(source.includes('sourceUrl'), false)
  assert.equal(source.includes('原链接'), false)
  assert.equal(source.includes('查看原链接'), false)
  assert.equal(source.includes('parentLabel'), false)
  assert.equal(source.includes('v-html'), false)
  // Retained private form still submits through authenticated clue flow.
  assert.match(source, /submitPublicMessage/)
  assert.match(source, /submitClue\(\{[\s\S]*?publicFields:/)
})

test('ClueReview.vue：审核响应不完整时合并保留详情/附件，附件按二进制另存且不内联', () => {
  const source = readFileSync(`${ROOT}/src/clues/ClueReview.vue`, 'utf8')
  assert.match(source, /const hasDetail = \[/)
  assert.match(source, /else if \(existing\)/)
  assert.match(source, /reviewReason: Object\.prototype\.hasOwnProperty\.call\(candidate, 'reviewReason'\)/)
  assert.match(source, /new Blob\(\[blob\], \{ type: 'application\/octet-stream' \}\)/)
  assert.match(source, /link\.download = filename/)
  assert.match(source, /URL\.revokeObjectURL/)
  assert.match(source, /kind === 'auth' && error\.status/)
  assert.equal(source.includes('v-html'), false)
})

test('Review.vue：未配置/无权门禁说明可用操作，线索面板仅在授权后渲染', () => {
  const source = readFileSync(`${ROOT}/src/views/Review.vue`, 'utf8')
  assert.match(source, /公开地图、数据查询与下载无需登录/)
  const authIndex = source.indexOf('v-if="reviewAuthorized"')
  const clueIndex = source.indexOf('<ClueReview')
  assert.ok(authIndex > 0 && clueIndex > authIndex, 'ClueReview 必须在授权分支内')
  assert.match(source, /请通过 Access 登录 \/review\//)
  assert.match(source, /未持有审核口令时，公开地图、数据查询与下载无需登录仍可使用/)
})


test('Clues.vue：刷新失败保留旧列表不卡 loading；POST 成功但列表失败用 sourceKey 校验并仅 GET 重试', () => {
  const source = readFileSync(`${ROOT}/src/views/Clues.vue`, 'utf8')
  assert.match(source, /publicStatus\.value = publicLoadFailureStatus\(publicItems\.value\.length > 0\)/)
  assert.match(source, /const posted = await submitPublicMessage\(/)
  assert.match(source, /const postedKey = posted\?\.sourceKey \|\| ''/)
  assert.match(source, /messagePendingSourceKey\.value = postedKey/)
  assert.match(source, /isPostedMessageAtTop\(publicItems\.value, messagePendingSourceKey\.value\)/)
  assert.match(source, /messageSuccess\.value = '已发表，公开列表已更新。'/)
  assert.match(source, /messageError\.value = '已发表，列表待刷新'/)
  assert.match(source, /@click="retryPendingMessageRefresh"/)
  assert.match(source, /messageRefreshing/)
  const retryStart = source.indexOf('async function retryPendingMessageRefresh()')
  const retryEnd = source.indexOf('async function onPublicSubmit()', retryStart)
  assert.ok(retryStart > 0 && retryEnd > retryStart)
  const retryBody = source.slice(retryStart, retryEnd)
  assert.equal(retryBody.includes('submitPublicMessage'), false, '刷新重试不得再次 POST')
  assert.match(retryBody, /await loadPublicClues\(\)/)
})
