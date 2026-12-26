/*
 * 审核台（/review/）定向单元测试 —— 仅合成数据，不联网、不写库、不发送邮件。
 * 运行：node --test qa/test_v4_moderation.mjs
 *
 * 覆盖面：
 *  1) 授权码校验与脱敏（不进 URL/日志/错误消息）
 *  2) 提案列表/详情归一化（version=0 合法、contactStatus、advices/decisions 字段）
 *  3) 决定请求体与 409 冲突处理
 *  4) 留言/线索归一化（公开 replies、私密 replies、邮箱脱敏、邮件状态）
 *  5) 回复与邮件重试接口（幂等键、私密上限、未配置不显示“已发送”）
 *  6) 401/403 一律归类为 auth 错误（页面据此清除授权码）
 *  7) 禁用面：无 v-html、无本地存储、无 console、无未校验外链渲染
 */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'
import * as VueSfc from '@vue/compiler-sfc'
import * as Vue from 'vue'
import * as VueSsr from 'vue/server-renderer'
import {
  AdminApiError,
  AdminAuthError,
  adminRequest,
  getContribution,
  getContributionContact,
  listContributions,
  listMessages,
  mailRetry,
  normalizeAdminToken,
  parseContributionDetail,
  parseContributionList,
  parseMessageList,
  scrubSecret,
  submitDecision,
  submitReply,
  MODERATION_LIMITS
} from '../src/review/moderationApi.js'
import {
  adviceLabel,
  adviceTone,
  baselineComparison,
  buildTextDiff,
  clipPlain,
  confidenceText,
  contributionStatus,
  contributionStatusLabel,
  decisionLabel,
  formatCount,
  kindLabel,
  mailStatusMeta,
  maskEmail,
  targetSummary,
  timeValue
} from '../src/review/moderationFormat.js'
import { LEGACY_REVIEW_MODULES, LEGACY_REVIEW_RUNTIME } from '../src/review/moderationLegacy.js'

const HERE = path.dirname(fileURLToPath(import.meta.url))
const ROOT = path.resolve(HERE, '..')

const ADMIN_TOKEN = 'A'.repeat(48)

function jsonResponse(body, status = 200, headers = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json; charset=utf-8', ...headers }
  })
}

/** 安装一次性 fetch 桩，返回记录到的请求。记录完自动恢复。 */
function withFetch(handler, fn) {
  const calls = []
  const previous = globalThis.fetch
  globalThis.fetch = async (url, init = {}) => {
    calls.push({ url: String(url), init })
    return handler(String(url), init)
  }
  return Promise.resolve()
    .then(() => fn(calls))
    .finally(() => {
      globalThis.fetch = previous
    })
}

const ITEM = {
  id: 'q-abc123',
  kind: 'attribute',
  origin: 'public-intake',
  status: 'pending',
  version: 0,
  target: { year: 1999, level: 'county', province: '110000', featureId: 'feat-1' },
  field: 'name',
  newValue: '新名称',
  baseline: '旧名称',
  reason: '依据地方志记载',
  evidence: [{ title: '地方志', url: 'https://example.org/a', locator: 'p.12' }],
  adviceCount: 1,
  decisionCount: 0,
  legacy: false,
  legacyIntakeId: null,
  createdAt: '2026-12-20T08:00:00Z',
  updatedAt: '2026-12-20T08:00:00Z'
}

/* ------------------------------------------------------------------ */
/* 1. 授权码：校验 + 脱敏                                              */
/* ------------------------------------------------------------------ */

test('授权码：空值/过短/不可打出字符被拒，错误不含授权码内容', () => {
  assert.throws(() => normalizeAdminToken(''), (e) => e instanceof AdminAuthError)
  assert.throws(() => normalizeAdminToken('short'), (e) => e instanceof AdminAuthError)
  // 与服务端一致：最短 32 字符
  assert.throws(() => normalizeAdminToken('A'.repeat(31)), (e) => e instanceof AdminAuthError)
  assert.equal(normalizeAdminToken('A'.repeat(32)), 'A'.repeat(32))
  // 含内部换行等不可发送字符：HTTP 头无法携带
  assert.throws(() => normalizeAdminToken(`${ADMIN_TOKEN}\n${ADMIN_TOKEN}`), (e) => e instanceof AdminAuthError)
  assert.throws(() => normalizeAdminToken(`${ADMIN_TOKEN}\ttail`), (e) => e instanceof AdminAuthError)
  // 正常授权码可去首尾空白后通过
  assert.equal(normalizeAdminToken(`  ${ADMIN_TOKEN}  `), ADMIN_TOKEN)
})

test('授权码：错误文本中不出现完整授权码片段', () => {
  const message = `请求失败 Authorization: Bearer ${ADMIN_TOKEN}`
  const scrubbed = scrubSecret(message, ADMIN_TOKEN)
  assert.ok(!scrubbed.includes(ADMIN_TOKEN))
  assert.ok(scrubbed.includes('[已隐藏]'))
  // 未给 token 时也能抹掉 Bearer 形态
  const bare = scrubSecret(`Bearer ${ADMIN_TOKEN}`, '')
  assert.ok(!bare.includes(ADMIN_TOKEN))
})

test('授权码：请求必须带 Bearer 且不带 Cookie 凭证', async () => {
  await withFetch(
    () => jsonResponse({ items: [] }),
    async (calls) => {
      await listContributions({ token: ADMIN_TOKEN })
      const init = calls[0].init
      assert.equal(init.headers.Authorization, `Bearer ${ADMIN_TOKEN}`)
      assert.equal(init.credentials, 'omit')
      assert.equal(init.cache, 'no-store')
      assert.equal(init.redirect, 'error')
      // 授权码不得出现在 URL 查询串中
      assert.ok(!calls[0].url.includes(ADMIN_TOKEN))
    }
  )
})

/* ------------------------------------------------------------------ */
/* 2. 提案归一化                                                       */
/* ------------------------------------------------------------------ */

test('提案列表：version=0 保留为 0，而不是被当作缺失', () => {
  const list = parseContributionList({ items: [ITEM], nextCursor: 'abc_-.~' })
  assert.equal(list.items.length, 1)
  assert.equal(list.items[0].version, 0)
  assert.equal(list.items[0].status, 'pending')
  assert.equal(list.items[0].target.year, 1999)
})

test('提案详情：advices/decisions/contactStatus 全部归一化', () => {
  const detail = parseContributionDetail({
    item: ITEM,
    advices: [{
      advice: 'support',
      confidence: 0.82,
      rationale: '与档案一致',
      evidence: [{ title: '档案', url: 'https://example.org/b' }],
      agentLabel: 'review-bot',
      createdAt: '2026-12-20T09:00:00Z'
    }],
    decisions: [{
      decision: 'approve',
      actorRole: 'admin',
      expectedVersion: 0,
      previousStatus: 'pending',
      newStatus: 'approved',
      reason: '核对无误',
      createdAt: '2026-12-20T10:00:00Z'
    }],
    contactStatus: 'present'
  })
  assert.equal(detail.item.id, 'q-abc123')
  assert.equal(detail.item.version, 0)
  assert.equal(detail.contactStatus, 'present')
  assert.equal(detail.advices.length, 1)
  assert.equal(detail.advices[0].advice, 'support')
  assert.equal(detail.decisions.length, 1)
  // 撤回依赖期望版本，0 必须保留
  assert.equal(detail.decisions[0].expectedVersion, 0)
  assert.equal(detail.decisions[0].previousStatus, 'pending')
})

test('提案详情：contactStatus 只接受 present/missing，其他记为 unknown', () => {
  const detail = parseContributionDetail({ item: ITEM, contactStatus: 'leaky-value' })
  assert.equal(detail.contactStatus, 'unknown')
})

test('提案详情：游标 base64url 形态可接受，非法游标丢弃', () => {
  const ok = parseContributionList({ items: [], nextCursor: 'MjAyNi0xMi0yMFQwODowMDowMFoKcS1hYmM' })
  assert.equal(ok.nextCursor, 'MjAyNi0xMi0yMFQwODowMDowMFoKcS1hYmM')
  const bad = parseContributionList({ items: [], nextCursor: 'has space' })
  assert.equal(bad.nextCursor, '')
})

test('提案详情：缺失 item 时不伪造数据', () => {
  const detail = parseContributionDetail({})
  assert.equal(detail.item, null)
  assert.deepEqual(detail.advices, [])
  assert.deepEqual(detail.decisions, [])
})

/* ------------------------------------------------------------------ */
/* 3. 决定请求与冲突                                                   */
/* ------------------------------------------------------------------ */

test('决定：version=0 允许提交，理由必填且不超过 1000 字', async () => {
  let body = null
  await withFetch(
    (_url, init) => {
      body = JSON.parse(init.body)
      return jsonResponse({ item: { ...ITEM, status: 'approved', version: 1 } })
    },
    async () => {
      const result = await submitDecision({
        token: ADMIN_TOKEN,
        id: 'q-abc123',
        decision: 'approve',
        version: 0,
        reason: '核对无误'
      })
      assert.deepEqual(body, { decision: 'approve', version: 0, reason: '核对无误' })
      assert.equal(result.item.status, 'approved')
      assert.equal(result.item.version, 1)
    }
  )
  await assert.rejects(
    () => submitDecision({ token: ADMIN_TOKEN, id: 'q-abc123', decision: 'approve', version: 0, reason: '   ' }),
    (e) => e instanceof AdminApiError && e.kind === 'validation'
  )
  await assert.rejects(
    () => submitDecision({ token: ADMIN_TOKEN, id: 'q-abc123', decision: 'approve', version: 0, reason: 'r'.repeat(1001) }),
    (e) => e instanceof AdminApiError && e.kind === 'validation'
  )
})

test('决定：非法动作与非法版本在前端就被拦下', async () => {
  await assert.rejects(
    () => submitDecision({ token: ADMIN_TOKEN, id: 'q-abc123', decision: 'publish', version: 0, reason: 'x' }),
    (e) => e instanceof AdminApiError && e.kind === 'validation'
  )
  await assert.rejects(
    () => submitDecision({ token: ADMIN_TOKEN, id: 'q-abc123', decision: 'approve', version: -1, reason: 'x' }),
    (e) => e instanceof AdminApiError && e.kind === 'validation'
  )
})

test('决定：409 归类为 conflict 并保留可重读信息', async () => {
  await withFetch(
    () => jsonResponse({ error: '条目状态已变化，请刷新后重试', code: 'version_conflict', currentVersion: 2 }, 409),
    async () => {
      await assert.rejects(
        () => submitDecision({ token: ADMIN_TOKEN, id: 'q-abc123', decision: 'approve', version: 0, reason: '核对' }),
        (e) => e instanceof AdminApiError && e.kind === 'conflict' && e.conflict === true && e.status === 409
      )
    }
  )
})

/* ------------------------------------------------------------------ */
/* 4. 401/403 一律归为 auth                                            */
/* ------------------------------------------------------------------ */

for (const status of [401, 403]) {
  test(`鉴权失败：${status} 抛 AdminAuthError（页面据此清除授权码）`, async () => {
    await withFetch(
      () => jsonResponse({ error: '需要管理员凭据', code: 'review_auth_required' }, status),
      async () => {
        await assert.rejects(
          () => listContributions({ token: ADMIN_TOKEN }),
          (e) => e instanceof AdminAuthError && e.status === status
        )
        await assert.rejects(
          () => listMessages({ token: ADMIN_TOKEN, kind: 'public' }),
          (e) => e instanceof AdminAuthError && e.status === status
        )
      }
    )
  })
}

test('鉴权失败：服务端回显的授权码不会进入错误消息', async () => {
  await withFetch(
    () => jsonResponse({ error: `bad token ${ADMIN_TOKEN}` }, 401),
    async () => {
      await assert.rejects(
        () => listContributions({ token: ADMIN_TOKEN }),
        (e) => e instanceof AdminAuthError && !e.message.includes(ADMIN_TOKEN)
      )
    }
  )
})

/* ------------------------------------------------------------------ */
/* 5. 联系方式（隐私）                                                 */
/* ------------------------------------------------------------------ */

test('联系方式：脱敏读取接口独立，返回值不含其他个人信息', async () => {
  let url0 = ''
  await withFetch(
    (url) => {
      url0 = url
      return jsonResponse({ contact: { username: '张三', email: 'zhang@example.org' }, contactStatus: 'present' })
    },
    async () => {
      const result = await getContributionContact({ token: ADMIN_TOKEN, id: 'q-abc123' })
      assert.ok(url0.endsWith('/contact'))
      assert.equal(result.contactStatus, 'present')
      assert.equal(result.contact.email, 'zhang@example.org')
      assert.deepEqual(Object.keys(result.contact).sort(), ['email', 'username'])
    }
  )
})

test('邮箱脱敏：保留首字符与域名', () => {
  assert.equal(maskEmail('zhang@example.org'), 'z***@example.org')
  assert.equal(maskEmail('not-an-email'), '')
  assert.equal(maskEmail(''), '')
})

/* ------------------------------------------------------------------ */
/* 6. 留言 / 线索                                                      */
/* ------------------------------------------------------------------ */

const PUBLIC_ITEM = {
  id: 41,
  sourceKey: 'message:00000000-0000-4000-8000-000000000041',
  body: '请问 1999 年该县代码是多少？',
  author: '访客甲',
  username: '访客甲',
  email: 'guest@example.org',
  source: '首页留言板',
  time: '2026-12-21',
  createdAt: '2026-12-21T02:00:00Z',
  status: 'accepted',
  replies: [{
    id: 42,
    sourceKey: 'reply:00000000-0000-4000-8000-000000000042',
    body: '该年代码为 110000。',
    author: 'CTAmap 管理员',
    createdAt: '2026-12-21T03:00:00Z',
    mailStatus: 'pending',
    mailAttemptCount: 0
  }]
}

const PRIVATE_ITEM = {
  id: 7,
  description: '某乡 1953 年划归邻县，附档案馆复印件。',
  source: '省档案馆 F-12',
  year: 1953,
  level: 'county',
  province: '110000',
  featureId: 'feat-7',
  name: '示例乡',
  status: 'pending',
  reviewReason: '',
  createdAt: '2026-12-22T01:00:00Z',
  file: { name: 'scan.pdf', size: 10240 },
  username: '研究者乙',
  email: 'researcher@example.org',
  replies: [{
    replyId: 'private-reply:00000000-0000-4000-8000-000000000007',
    body: '已收到，正在核对。',
    createdAt: '2026-12-22T02:00:00Z',
    mailStatus: 'sent',
    mailAttemptCount: 1
  }]
}

test('留言列表：公开 replies 与邮件状态归一化', () => {
  const list = parseMessageList({ items: [PUBLIC_ITEM], nextBefore: 41 }, 'public')
  assert.equal(list.items.length, 1)
  const item = list.items[0]
  assert.equal(item.kind, 'public')
  assert.equal(item.id, '41')
  assert.equal(item.replies.length, 1)
  assert.equal(item.replies[0].mailStatus, 'pending')
  assert.equal(list.nextBefore, 41)
})

test('留言列表：私密线索 replies 与附件归一化', () => {
  const list = parseMessageList({ items: [PRIVATE_ITEM], nextBefore: 7 }, 'private')
  const item = list.items[0]
  assert.equal(item.kind, 'private')
  assert.equal(item.id, '7')
  assert.equal(item.year, 1953)
  assert.equal(item.file.name, 'scan.pdf')
  assert.equal(item.file.size, 10240)
  assert.equal(item.replies[0].mailStatus, 'sent')
  // 附件不携带任何下载地址
  assert.equal(Object.keys(item.file).sort().join(','), 'name,size')
})

test('留言列表：私密 id 必须为正整数，异常项被丢弃', () => {
  const list = parseMessageList({ items: [{ ...PRIVATE_ITEM, id: 'drop:table' }] }, 'private')
  assert.equal(list.items.length, 0)
})

test('邮件状态：待发/重试不显示为已发送', () => {
  for (const status of ['pending', 'sending', 'retryable', 'unknown', 'failed']) {
    assert.notEqual(mailStatusMeta(status).label, '邮件已发送')
  }
  assert.equal(mailStatusMeta('sent').label, '邮件已发送')
  assert.equal(mailStatusMeta(null).label, '无邮件记录')
})

/* ------------------------------------------------------------------ */
/* 7. 回复与邮件重试                                                   */
/* ------------------------------------------------------------------ */

test('回复：公开留言走 /:id/reply，幂等键可缺省', async () => {
  let url0 = ''
  let body = null
  await withFetch(
    (url, init) => {
      url0 = url
      body = JSON.parse(init.body)
      return jsonResponse({ replySourceKey: 'reply:x', idempotentReplay: false, mailQueued: true, mail: { status: 'pending' } }, 201)
    },
    async () => {
      const result = await submitReply({
        token: ADMIN_TOKEN,
        kind: 'public',
        id: '41',
        body: '已回复'
      })
      assert.ok(url0.endsWith('/api/admin/messages/41/reply'))
      assert.deepEqual(body, { body: '已回复' })
      assert.equal(result.httpStatus, 201)
      assert.equal(result.mailQueued, true)
      assert.equal(result.mailStatus, 'pending')
    }
  )
})

test('回复：私密线索走 /private/:id/reply 且上限 2000 字', async () => {
  let url0 = ''
  await withFetch(
    (url) => {
      url0 = url
      return jsonResponse({ replyId: 'private-reply:y', idempotentReplay: false, mailQueued: false, mail: null }, 201)
    },
    async () => {
      await submitReply({ token: ADMIN_TOKEN, kind: 'private', id: '7', body: '已核对' })
      assert.ok(url0.endsWith('/api/admin/messages/private/7/reply'))
    }
  )
  await assert.rejects(
    () => submitReply({ token: ADMIN_TOKEN, kind: 'private', id: '7', body: 'x'.repeat(2001) }),
    (e) => e instanceof AdminApiError && e.kind === 'validation'
  )
})

test('回复：同一幂等键不同正文由服务端 409，前端归为 conflict', async () => {
  await withFetch(
    () => jsonResponse({ error: '同一幂等键不能提交不同内容', code: 'idempotency_conflict' }, 409),
    async () => {
      await assert.rejects(
        () => submitReply({
          token: ADMIN_TOKEN,
          kind: 'public',
          id: '41',
          body: '第二次不同内容',
          idempotencyKey: 'k-1'
        }),
        (e) => e instanceof AdminApiError && e.kind === 'conflict'
      )
    }
  )
})

test('邮件重试：未配置传输时不报“已发送”，返回原因码', async () => {
  await withFetch(
    () => jsonResponse({ attempted: false, reason: 'transport_unconfigured' }),
    async () => {
      const result = await mailRetry({ token: ADMIN_TOKEN })
      assert.equal(result.attempted, false)
      assert.equal(result.reason, 'transport_unconfigured')
    }
  )
})

test('邮件重试：POST 到 /mail-retry 且带 JSON 空体', async () => {
  let method = ''
  let url0 = ''
  await withFetch(
    (url, init) => {
      method = init.method
      url0 = url
      return jsonResponse({ attempted: true, status: 'sent' })
    },
    async () => {
      const result = await mailRetry({ token: ADMIN_TOKEN })
      assert.equal(method, 'POST')
      assert.ok(url0.endsWith('/api/admin/messages/mail-retry'))
      assert.equal(result.attempted, true)
      assert.equal(result.status, 'sent')
    }
  )
})

/* ------------------------------------------------------------------ */
/* 8. 纯展示辅助                                                       */
/* ------------------------------------------------------------------ */

test('文本差异：只标注变化区间，未变化部分保持原样', () => {
  const diff = buildTextDiff('河北省石家庄市', '河北省石家庄地区')
  assert.ok(diff)
  const beforeText = diff.before.map((s) => s.text).join('')
  const afterText = diff.after.map((s) => s.text).join('')
  assert.equal(beforeText, '河北省石家庄市')
  assert.equal(afterText, '河北省石家庄地区')
  assert.ok(diff.before.some((s) => s.changed))
  assert.ok(diff.after.some((s) => s.changed))
  assert.equal(buildTextDiff('同样', '同样'), null)
})

test('状态与意见文案：未知值安全降级', () => {
  assert.equal(contributionStatus('weird'), 'unknown')
  assert.equal(contributionStatusLabel('weird'), '状态未知')
  assert.equal(adviceLabel('support'), '建议通过')
  assert.equal(adviceLabel('oppose'), '建议驳回')
  assert.equal(adviceTone('insufficient'), 'warning')
  assert.equal(decisionLabel('revert'), '撤回')
  assert.equal(kindLabel('attribute'), '属性提案')
})

test('目标摘要与计数：缺失字段不臆造', () => {
  assert.equal(targetSummary(null), '未记录目标')
  assert.equal(targetSummary({ year: 1999, level: 'county', province: '110000' }), '1999 年 · 县级 · 110000')
  assert.equal(formatCount(1234), '1,234')
  assert.equal(confidenceText(0.82), '82%')
  assert.equal(confidenceText(82), '82%')
  assert.equal(confidenceText(-1), '')
  assert.equal(clipPlain('x'.repeat(400), 10), 'xxxxxxxxxx…')
})

test('时间线排序键：非法时间归零，仍可稳定排序', () => {
  assert.ok(timeValue('2026-12-20T08:00:00Z') > 0)
  assert.equal(timeValue('not-a-date'), 0)
  assert.equal(timeValue(null), 0)
})

/* ------------------------------------------------------------------ */
/* 9. 安全面：静态检查                                                 */
/* ------------------------------------------------------------------ */

const MODERATION_FILES = [
  'src/review/moderationApi.js',
  'src/review/moderationFormat.js',
  'src/review/ModerationApp.vue',
  'src/review/ModerationProposalPanel.vue',
  'src/review/ModerationMessagesPanel.vue',
  'src/review/ModerationValueView.vue',
  'src/review/ModerationGeometryCompare.vue',
  'src/views/Review.vue'
]

function read(rel) {
  return fs.readFileSync(path.join(ROOT, rel), 'utf8')
}

/** 去掉 JS 块注释/行注释与 HTML 注释，静态禁令只针对可执行/可渲染内容。 */
function stripComments(text) {
  return text
    .replace(/\/\*[\s\S]*?\*\//g, '')
    .replace(/<!--[\s\S]*?-->/g, '')
    .replace(/(^|[^:'"`])\/\/[^\n]*/g, '$1')
}

test('禁用面：不使用 v-html / 本地存储 / 控制台输出 / 会话探测', () => {
  for (const rel of MODERATION_FILES) {
    const code = stripComments(read(rel))
    assert.ok(!/v-html/.test(code), `${rel} 不得使用 v-html`)
    assert.ok(!/localStorage|sessionStorage|document\.cookie/.test(code), `${rel} 不得使用本地存储`)
    assert.ok(!/console\.(log|info|warn|error|debug)/.test(code), `${rel} 不得打印控制台`)
  }
  // /review/ 视图不得再探测旧会话接口
  const review = stripComments(read('src/views/Review.vue'))
  assert.ok(!/fetchSession|api\/session|isReviewRole/.test(review), 'Review.vue 不得依赖旧会话角色')
  assert.ok(!/X-Review-Token/.test(review), 'Review.vue 不得再使用本机审阅口令')
})

test('禁用面：页面不渲染可点击外链（证据链接只做纯文本）', () => {
  const proposal = read('src/review/ModerationProposalPanel.vue')
  // 证据区只输出文本，不构造 <a href>
  assert.ok(!/<a[^>]*href="\{\{\s*ev\.url/.test(proposal))
  assert.ok(!/target="_blank"/.test(proposal))
})

test('授权码：页面不写入 URL、不持久化、不写进 console', () => {
  const app = stripComments(read('src/review/ModerationApp.vue'))
  const api = stripComments(read('src/review/moderationApi.js'))
  for (const text of [app, api]) {
    assert.ok(!/location\.(href|search|hash|assign|replace)\s*=/.test(text), '不得把授权码写入地址栏')
    assert.ok(!/history\.(pushState|replaceState)/.test(text), '不得写入浏览历史')
    assert.ok(!/localStorage|sessionStorage/.test(text), '不得持久化授权码')
  }
  // 输入框类型必须是 password，避免明文回显
  assert.ok(/type="password"/.test(app), '授权码输入框应为 password')
})

test('退出清理：存在显式清空授权码的路径', () => {
  const app = read('src/review/ModerationApp.vue')
  const code = stripComments(app)
  assert.ok(/token\.value = ''/g.test(code), '退出/鉴权失败时必须清空 token')
  assert.ok(/onPageHide|pagehide/.test(code), '页面隐藏时应抹掉内存中的授权码')
  assert.ok(/pageshow/.test(code) && /persisted/.test(code), '从后退缓存恢复时应重置授权状态')
  assert.ok(/auth-failure/.test(code), '子面板应通过 auth-failure 上报鉴权失败')
  // 必须先验证再显示“已确认”，不能一提交就宣称已解锁。
  assert.ok(/正在验证授权/.test(code), '验证中应提示“正在验证授权”')
  assert.ok(/授权已确认/.test(code), '验证通过后才显示“授权已确认”')
  assert.ok(!/已解锁/.test(code), '不再使用“已解锁”的提前宣告文案')
  assert.ok(/listContributions/.test(code), '授权验证必须真实请求一次列表接口')
})

test('SFC 语法：关键组件可被编译器解析', async () => {
  const sfc = await import('@vue/compiler-sfc')
  for (const rel of MODERATION_FILES.filter((f) => f.endsWith('.vue'))) {
    const source = read(rel)
    const { descriptor, errors } = sfc.parse(source, { filename: rel })
    assert.equal(errors.length, 0, `${rel} 解析错误：${errors.map((e) => e.message).join(' | ')}`)
    assert.ok(descriptor.template, `${rel} 缺少 template`)
    const script = sfc.compileScript(descriptor, { id: 'test' })
    assert.ok(script.content.length > 0)
    const template = sfc.compileTemplate({
      source: descriptor.template.content,
      filename: rel,
      id: 'test'
    })
    assert.equal(template.errors.length, 0, `${rel} 模板错误：${template.errors.map(String).join(' | ')}`)
  }
})

test('历史组件归档：登记路径存在、默认不挂载、Review 不再引入旧账号流程', () => {
  assert.equal(LEGACY_REVIEW_RUNTIME.mounted, false)
  assert.equal(LEGACY_REVIEW_RUNTIME.auth, 'admin-bearer-only')
  for (const entry of LEGACY_REVIEW_MODULES) {
    assert.ok(fs.existsSync(path.join(ROOT, entry.path)), `归档文件应保留：${entry.path}`)
    assert.equal(entry.status, 'archived')
  }
  const review = stripComments(read('src/views/Review.vue'))
  assert.ok(!/TopologyReview|ClueReview/.test(read('src/views/Review.vue').replace(/\/\*[\s\S]*?\*\//g, '')
    .replace(/<!--[\s\S]*?-->/g, '')), 'Review.vue 不得挂载旧审核组件')
  assert.ok(/ModerationApp/.test(review), 'Review.vue 应挂载新审核台')
})

test('配置常量：公开回复上限 5000、私密 2000、请求体上限一致', () => {
  assert.equal(MODERATION_LIMITS.MAX_BODY_CHARS, 5000)
  assert.equal(MODERATION_LIMITS.MAX_PRIVATE_REPLY, 2000)
  assert.equal(MODERATION_LIMITS.MAX_IDEMPOTENCY_KEY, 128)
})

/* ------------------------------------------------------------------ */
/* 10. 端点形状：不产生多余请求                                        */
/* ------------------------------------------------------------------ */

test('列表请求：全部状态显式发送 status=all（服务端缺省是 pending，不能省略）', async () => {
  let url0 = ''
  await withFetch(
    (url) => {
      url0 = url
      return jsonResponse({ items: [] })
    },
    async () => {
      await listContributions({ token: ADMIN_TOKEN, status: 'all', limit: 20 })
      assert.equal(url0, '/api/admin/contributions?status=all&limit=20')
      await listContributions({ token: ADMIN_TOKEN, status: 'pending', limit: 20 })
      assert.equal(url0, '/api/admin/contributions?status=pending&limit=20')
    }
  )
})

test('列表请求：类型筛选只接受白名单值，并作为 kind 参数发送', async () => {
  let url0 = ''
  await withFetch(
    (url) => {
      url0 = url
      return jsonResponse({ items: [] })
    },
    async () => {
      await listContributions({ token: ADMIN_TOKEN, status: 'pending', kind: 'geometry', limit: 20 })
      assert.equal(url0, '/api/admin/contributions?status=pending&kind=geometry&limit=20')
      await assert.rejects(
        () => listContributions({ token: ADMIN_TOKEN, kind: 'html' }),
        (e) => e instanceof AdminApiError && e.kind === 'validation'
      )
    }
  )
})

test('留言请求：kind/limit/before 参数编码正确', async () => {
  let url0 = ''
  await withFetch(
    (url) => {
      url0 = url
      return jsonResponse({ items: [], nextBefore: null })
    },
    async () => {
      await listMessages({ token: ADMIN_TOKEN, kind: 'private', limit: 50, before: 41 })
      assert.equal(url0, '/api/admin/messages?kind=private&limit=50&before=41')
    }
  )
})

test('详情请求：id 经过编码，非白名单 id 被拒', async () => {
  await assert.rejects(
    () => getContribution({ token: ADMIN_TOKEN, id: '../etc/passwd' }),
    (e) => e instanceof AdminApiError && e.kind === 'validation'
  )
  let url0 = ''
  await withFetch(
    (url) => {
      url0 = url
      return jsonResponse({ item: ITEM })
    },
    async () => {
      await getContribution({ token: ADMIN_TOKEN, id: 'q-abc123' })
      assert.equal(url0, '/api/admin/contributions/q-abc123')
    }
  )
})

test('adminRequest：网络错误归为 network，不吞掉 AbortError', async () => {
  const previous = globalThis.fetch
  globalThis.fetch = async () => { throw new TypeError('failed to fetch') }
  try {
    await assert.rejects(
      () => adminRequest('/api/admin/contributions?limit=1', { token: ADMIN_TOKEN }),
      (e) => e instanceof AdminApiError && e.kind === 'network'
    )
    const abort = Object.assign(new Error('aborted'), { name: 'AbortError' })
    globalThis.fetch = async () => { throw abort }
    await assert.rejects(
      () => adminRequest('/api/admin/contributions?limit=1', { token: ADMIN_TOKEN }),
      (e) => e.name === 'AbortError'
    )
  } finally {
    globalThis.fetch = previous
  }
})

/* ================================================================== */
/* 11. 运行时渲染：自定义 Vue host（无浏览器、无网络）                    */
/* ================================================================== */

/*
 * 用 @vue/compiler-sfc 现场编译 .vue，再装进内存节点树渲染并跑 onMounted。
 * 目的是捕获单元测试抓不到的 setup 运行时错误（例如未 import 的 reactive）
 * 与模板渲染错误，确保 /review/ 的“提案审核” tabpanel 真实挂载出内容。
 */

const RENDER_ROOT = ROOT

function makeMemoryNode(type, extra = {}) {
  return { nodeType: type, children: [], parent: null, props: {}, text: '', ...extra }
}

function makeMemoryNodeOps() {
  const ops = {
    createElement(tag) {
      const el = makeMemoryNode('el', { tag, style: {}, className: '' })
      el.listeners = {}
      el.addEventListener = (type, fn) => {
        ;(el.listeners[type] = el.listeners[type] || []).push(fn)
      }
      el.removeEventListener = (type, fn) => {
        const list = el.listeners[type]
        if (!list) return
        const idx = list.indexOf(fn)
        if (idx >= 0) list.splice(idx, 1)
      }
      el.getRootNode = () => ({})
      el.getAttribute = (name) => (name in el.props ? String(el.props[name]) : null)
      el.setAttribute = (name, value) => { el.props[name] = value }
      el.removeAttribute = (name) => { delete el.props[name] }
      el.focus = () => { el.focused = true }
      el.select = () => { el.selected = true }
      el.scrollIntoView = () => {}
      return el
    },
    createText: (text) => makeMemoryNode('text', { text }),
    createComment: (text) => makeMemoryNode('comment', { text }),
    setText(node, text) { node.text = text },
    setElementText(el, text) {
      el.children = text ? [Object.assign(makeMemoryNode('text', { text }), { parent: el })] : []
    },
    insert(child, parent, anchor) {
      if (child.parent) ops.remove(child)
      child.parent = parent
      if (anchor) {
        const idx = parent.children.indexOf(anchor)
        parent.children.splice(idx < 0 ? parent.children.length : idx, 0, child)
      } else {
        parent.children.push(child)
      }
    },
    remove(child) {
      const parent = child.parent
      if (!parent) return
      const idx = parent.children.indexOf(child)
      if (idx >= 0) parent.children.splice(idx, 1)
      child.parent = null
    },
    parentNode: (node) => node.parent || null,
    nextSibling(node) {
      const parent = node.parent
      if (!parent) return null
      const idx = parent.children.indexOf(node)
      return parent.children[idx + 1] || null
    },
    patchProp(el, key, _prev, next) {
      if (next === null || next === undefined) delete el.props[key]
      else el.props[key] = next
    },
    querySelector: () => null,
    setScopeId(el, id) { el.props.__scopeId = id }
  }
  return ops
}

function memoryText(node) {
  if (!node) return ''
  if (node.nodeType === 'text') return node.text
  if (node.nodeType === 'comment') return ''
  return (node.children || []).map(memoryText).join('')
}

function findNodes(node, predicate, out = []) {
  if (!node) return out
  if (predicate(node)) out.push(node)
  for (const child of node.children || []) findNodes(child, predicate, out)
  return out
}

const sfcModuleCache = new Map()

function resolveSfcSpecifier(spec, fromFile) {
  if (spec === 'vue' || spec === 'vue/server-renderer') return spec
  if (spec.startsWith('.')) return path.resolve(path.dirname(fromFile), spec)
  throw new Error(`测试加载器不支持的导入：${spec}`)
}

function expandImportClause(clause, tmp) {
  const out = []
  const text = clause.trim()
  const braceAt = text.indexOf('{')
  const head = braceAt >= 0 ? text.slice(0, braceAt).replace(/,\s*$/, '').trim() : text
  const tail = braceAt >= 0 ? text.slice(braceAt) : ''
  if (head.startsWith('* as')) {
    out.push(`const ${head.slice(5).trim()} = ${tmp};`)
  } else if (head) {
    out.push(`const ${head} = (${tmp} && ${tmp}.default !== undefined) ? ${tmp}.default : ${tmp};`)
  }
  if (tail) {
    const inner = tail.replace(/^\{|\}$/g, '')
    const pairs = inner
      .split(',')
      .map((part) => part.trim())
      .filter(Boolean)
      .map((part) => {
        const m = /^(\S+)\s+as\s+(\S+)$/.exec(part)
        return m ? `${m[1]}: ${m[2]}` : part
      })
    out.push(`const { ${pairs.join(', ')} } = ${tmp};`)
  }
  return out.join('\n')
}

async function loadSfcModule(absPath, { ssr = false } = {}) {
  const cacheKey = `${ssr ? 'ssr:' : ''}${absPath}`
  if (sfcModuleCache.has(cacheKey)) return sfcModuleCache.get(cacheKey)
  const pending = (async () => {
    if (!absPath.endsWith('.vue')) return import(pathToFileURL(absPath).href)
    const source = fs.readFileSync(absPath, 'utf8')
    const { descriptor, errors } = VueSfc.parse(source, { filename: absPath })
    if (errors.length) throw errors[0]
    const compiled = VueSfc.compileScript(descriptor, {
      id: 'moderation-test',
      inlineTemplate: true,
      // 内存宿主只处理 Vue 节点，不插入预生成的 HTML。
      templateOptions: { ssr, compilerOptions: { hoistStatic: false } }
    })
    let code = compiled.content
    const importRe = /^import\s+([\s\S]*?)\s+from\s+['"]([^'"]+)['"];?[\r\n]*/gm
    const statements = []
    code = code.replace(importRe, (_match, clause, spec) => {
      statements.push([clause, spec])
      return ''
    })
    const lines = []
    let index = 0
    for (const [clause, spec] of statements) {
      const tmp = `__mod${index++}`
      lines.push(`const ${tmp} = await __import(${JSON.stringify(resolveSfcSpecifier(spec, absPath))});`)
      lines.push(expandImportClause(clause, tmp))
    }
    code = code.replace(/export\s+default\s+/, 'const __sfc__ = ')
    code += '\nreturn { default: __sfc__ };'
    const factory = new Function('__import', `return (async () => {\n${lines.join('\n')}\n${code}\n})()`)
    return factory(async (spec) => {
      if (spec === 'vue') return Vue
      if (spec === 'vue/server-renderer') return VueSsr
      return loadSfcModule(spec, { ssr })
    })
  })()
  sfcModuleCache.set(cacheKey, pending)
  return pending
}

const flushRender = (ms = 80) => new Promise((resolve) => setTimeout(resolve, ms))

/** 挂载一个页面组件到内存节点树并返回操作句柄；结束后必须 unmount。 */
async function mountMemory(relFile, props = {}, fetchImpl = null) {
  const hadDocument = Object.prototype.hasOwnProperty.call(globalThis, 'Document')
  const hadShadowRoot = Object.prototype.hasOwnProperty.call(globalThis, 'ShadowRoot')
  if (typeof globalThis.Document === 'undefined') globalThis.Document = class Document {}
  if (typeof globalThis.ShadowRoot === 'undefined') globalThis.ShadowRoot = class ShadowRoot {}
  const previousFetch = globalThis.fetch
  if (typeof fetchImpl === 'function') globalThis.fetch = fetchImpl
  const ops = makeMemoryNodeOps()
  const module = await loadSfcModule(path.join(RENDER_ROOT, relFile))
  const { createApp } = Vue.createRenderer(ops)
  const container = makeMemoryNode('el', { tag: 'div' })
  const app = createApp(module.default, props)
  const errors = []
  app.config.errorHandler = (error) => errors.push(error)
  app.config.warnHandler = (message) => errors.push(new Error(`VUE_WARN ${message}`))
  app.mount(container)
  const restore = () => {
    globalThis.fetch = previousFetch
    if (!hadDocument) delete globalThis.Document
    if (!hadShadowRoot) delete globalThis.ShadowRoot
  }
  return {
    container,
    errors,
    text: () => memoryText(container),
    nodes: (predicate) => findNodes(container, predicate),
    async unmount() {
      app.unmount()
      restore()
    },
    restore
  }
}

/** 在授权码关卡输入并提交，返回输入节点。 */
async function submitTokenForm(handle, token) {
  const inputs = handle.nodes((node) => node.tag === 'input')
  assert.equal(inputs.length, 1, '授权关卡应有且仅有一个输入框')
  const input = inputs[0]
  input.value = token
  for (const listener of input.listeners.input || []) listener({ target: input })
  await flushRender(10)
  const forms = handle.nodes((node) => node.tag === 'form')
  assert.equal(forms.length, 1, '授权关卡应有表单')
  await forms[0].props.onSubmit({ preventDefault() {} })
  await flushRender(140)
  return input
}

const FEATURE_ID = '526c96e9'.repeat(16)
const BASE_REF = '2ded1aba'.repeat(8)

const REAL_SAMPLE = Object.freeze({
  id: 'q-editor-note-1',
  kind: 'attribute',
  origin: 'editor',
  status: 'advised',
  version: 0,
  target: { year: 1999, level: 'county', province: '110000', featureId: FEATURE_ID },
  field: 'note',
  newValue: '补充说明',
  baseline: { oldValue: null, baseRef: BASE_REF, identityRef: 'a'.repeat(64), baseAttrVersion: 0 },
  reason: '依据档案',
  evidence: [{ title: '纸质档案', locator: 'p1' }, { title: '在线档案', url: 'https://example.org/a' }],
  adviceCount: 1,
  decisionCount: 0,
  legacy: false,
  legacyIntakeId: null,
  createdAt: '2026-12-20T08:00:00Z',
  updatedAt: '2026-12-20T08:00:00Z'
})

const REAL_ADVICE = Object.freeze({
  advice: 'support',
  confidence: 0.82,
  rationale: '与档案一致',
  evidence: [],
  agentLabel: 'review-bot',
  createdAt: '2026-12-20T09:00:00Z'
})

function makeModerationFetch(log, { authFail = false, offline = false, messages = [], item = REAL_SAMPLE } = {}) {
  return async (url, init = {}) => {
    log.push({ url: String(url), init })
    if (offline) throw new TypeError('network disabled in tests')
    const headers = { 'Content-Type': 'application/json; charset=utf-8' }
    if (authFail) return new Response(JSON.stringify({ error: '' }), { status: 401, headers })
    const target = String(url)
    if (target.includes('/api/admin/contributions?')) {
      return new Response(JSON.stringify({ items: [item], nextCursor: null }), { status: 200, headers })
    }
    if (/\/api\/admin\/contributions\/[^/]+$/.test(target)) {
      return new Response(JSON.stringify({
        item,
        advices: [REAL_ADVICE],
        decisions: [],
        contactStatus: 'missing'
      }), { status: 200, headers })
    }
    if (target.includes('/api/admin/messages')) {
      return new Response(JSON.stringify({ items: messages, nextBefore: null }), { status: 200, headers })
    }
    return new Response(JSON.stringify({ error: 'not found' }), { status: 404, headers })
  }
}

test('运行时渲染：提案审核面板挂载成功并显示 advised / version 0 / editor note', async () => {
  const log = []
  const handle = await mountMemory(
    'src/review/ModerationProposalPanel.vue',
    { token: ADMIN_TOKEN },
    makeModerationFetch(log)
  )
  try {
    await flushRender(140)
    assert.deepEqual(handle.errors, [], '提案面板不得有运行时错误')
    const text = handle.text().replace(/\s+/g, ' ')
    assert.match(text, /全部/)
    assert.match(text, /机器已建议/)
    assert.match(text, /备注/)
    assert.match(text, /v0/)
    assert.match(text, /来源 编辑器提交/)
    assert.match(text, /编辑器提交（editor）/)
    const [before, after] = handle.nodes((node) => node.tag === 'section' && node.props['aria-label']?.startsWith('修改'))
    assert.match(memoryText(before), /修改前.*原字段为空/)
    assert.doesNotMatch(memoryText(before), /baseRef|补充说明/)
    assert.match(memoryText(after), /修改后.*补充说明/)
    const [technical] = handle.nodes((node) => node.tag === 'details')
    assert.ok(technical && !Object.hasOwn(technical.props, 'open'))
    assert.ok(memoryText(technical).includes(FEATURE_ID))
    assert.ok(memoryText(technical).includes(BASE_REF))
    assert.match(memoryText(technical), /"baseAttrVersion":0/)
    const headings = handle.nodes((node) => /mprop__row-title|mdetail__target/.test(node.props.class || ''))
    assert.equal(headings.length, 2)
    for (const heading of headings) {
      assert.match(memoryText(heading), /1999 年 · 县级 · 110000 · 要素 526c96e9…/)
      assert.ok(!memoryText(heading).includes(FEATURE_ID))
    }
    assert.match(text, /证据 2 条/)
    const evidence = handle.nodes((node) => node.tag === 'li' && node.props.class === 'mdetail__evidence-item')
    assert.match(memoryText(evidence[0]), /纸质档案.*p1/)
    assert.equal(findNodes(evidence[0], (node) => node.props.class === 'mdetail__evidence-url').length, 0)
    assert.doesNotMatch(memoryText(evidence[0]), /链接|跳转/)
    assert.match(memoryText(evidence[1]), /https:\/\/example\.org\/a/)
    assert.equal(findNodes(evidence[1], (node) => node.tag === 'a').length, 0)
    assert.match(text, /建议通过/)
    assert.match(text, /处理时间线（只读）/)
    // 默认“全部”筛选：必须显式发送 status=all，否则服务端默认只返回 pending。
    const listCall = log.find((c) => c.url.includes('/api/admin/contributions?'))
    assert.ok(listCall, '应请求提案列表')
    assert.ok(listCall.url.includes('status=all'), '默认筛选应发送 status=all')
    assert.equal(listCall.init.headers.Authorization, `Bearer ${ADMIN_TOKEN}`)
    // 详情接口只按 item.id 请求
    assert.ok(log.some((c) => /\/api\/admin\/contributions\/q-editor-note-1$/.test(c.url)))
  } finally {
    await handle.unmount()
  }
})

test('运行时渲染：有旧值时做文本差异，缺失时不推断旧值', async () => {
  const cases = [
    [null, '无基线，原值未核实', false],
    [{ baseRef: BASE_REF }, '无基线，原值未核实', false],
    [{ oldValue: '原有说明', baseRef: BASE_REF }, '原有说明', true],
    ['原有说明', '原有说明', true]
  ]
  for (const [baseline, expected, hasDiff] of cases) {
    const item = { ...REAL_SAMPLE, origin: 'api', baseline }
    const handle = await mountMemory('src/review/ModerationProposalPanel.vue', { token: ADMIN_TOKEN },
      makeModerationFetch([], { item }))
    try {
      await flushRender()
      assert.deepEqual(handle.errors, [])
      assert.match(handle.text(), /接口提交（api）/)
      const [before] = handle.nodes((node) => node.tag === 'section' && node.props['aria-label']?.startsWith('修改前'))
      assert.ok(memoryText(before).includes(expected))
      assert.doesNotMatch(memoryText(before), /baseRef|补充说明|原字段为空/)
      assert.equal(findNodes(before, (node) => node.props.class === 'is-changed').length > 0, hasDiff)
    } finally {
      await handle.unmount()
    }
  }
})

test('运行时渲染：包含旧几何的基线仍可绘制两侧图形', async (t) => {
  const item = {
    ...REAL_SAMPLE,
    kind: 'geometry',
    field: '',
    baseline: { oldValue: { type: 'Point', coordinates: [116, 39] }, baseRef: BASE_REF },
    newValue: { type: 'Point', coordinates: [117, 40] }
  }
  const handle = await mountMemory('src/review/ModerationProposalPanel.vue', { token: ADMIN_TOKEN },
    makeModerationFetch([], { item }))
  t.after(() => handle.unmount())
  await flushRender()
  assert.deepEqual(handle.errors, [])
  assert.match(handle.text(), /几何对照/)
  assert.equal(handle.nodes((node) => node.tag === 'circle').length, 2)
})

test('SSR：授权前仅渲染关卡，旧值的明确空与缺失分别呈现', async () => {
  const { default: Gate } = await loadSfcModule(path.join(ROOT, 'src/review/ModerationApp.vue'), { ssr: true })
  const { default: ValueView } = await loadSfcModule(path.join(ROOT, 'src/review/ModerationValueView.vue'), { ssr: true })
  await withFetch(() => assert.fail('SSR 不得发出请求'), async (calls) => {
    const gate = await VueSsr.renderToString(Vue.createSSRApp(Gate))
    assert.match(gate, /输入管理员授权码/)
    assert.doesNotMatch(gate, /授权已确认|修改前后对照/)
    assert.equal(calls.length, 0)
  })
  for (const [baseline, expected] of [[REAL_SAMPLE.baseline, '原字段为空'], [null, '无基线，原值未核实']]) {
    const { item } = parseContributionDetail({ item: { ...REAL_SAMPLE, baseline } })
    const { before } = baselineComparison(item.baseline)
    const html = await VueSsr.renderToString(Vue.createSSRApp(ValueView, { label: '修改前', value: before }))
    assert.ok(html.includes(expected))
    assert.doesNotMatch(html, /baseRef|补充说明/)
  }
})

test('运行时渲染：/review/ 授权码关卡→验证→提案与留言 tabpanel（真实挂载）', async () => {
  const log = []
  const handle = await mountMemory('src/review/ModerationApp.vue', {}, makeModerationFetch(log))
  try {
    await flushRender(30)
    // 未解锁：不请求任何数据，且关卡不暴露配置变量名/账号体系旧提示。
    assert.equal(log.length, 0, '授权前不得发出任何 API 请求')
    const gateText = handle.text()
    assert.match(gateText, /输入管理员授权码/)
    assert.ok(!/CTA_ADMIN_TOKEN|Authorization|Bearer|普通账号|访客|公开账号/i.test(gateText),
      '授权码页不应出现配置变量名、鉴权头或账号等陈旧提示')
    assert.ok(!/授权已确认/.test(gateText), '验证前不得显示授权已确认')

    await submitTokenForm(handle, ADMIN_TOKEN)
    assert.deepEqual(handle.errors, [], '解锁后不得有运行时错误')
    const text = handle.text().replace(/\s+/g, ' ')
    assert.match(text, /授权已确认/)
    // 修复回归：选中的“提案审核”tabpanel 必须有完整内容（此前 setup 因 reactive 未导入直接失败）
    assert.match(text, /全部 1/)
    assert.match(text, /机器已建议/)
    assert.match(text, /备注/)
    assert.match(text, /v0/)
    assert.match(text, /来源 编辑器提交/)
    assert.match(text, /修改前后对照/)
    assert.match(text, /审核决定/)
    // 验证请求：按次序先探测再拉列表，均为 Bearer 且固定路径
    const firstAuth = log[0]
    assert.equal(firstAuth.init.headers.Authorization, `Bearer ${ADMIN_TOKEN}`)
    assert.ok(firstAuth.url.startsWith('/api/admin/contributions?'))

    // 切到“留言”：面板应真实挂载（空列表状态）
    const tabButtons = handle.nodes((node) => node.tag === 'button')
    const msgTab = tabButtons.find((node) => memoryText(node).trim() === '留言')
    assert.ok(msgTab, '应存在“留言”页签')
    await msgTab.props.onClick({ preventDefault() {} })
    await flushRender(140)
    assert.deepEqual(handle.errors, [])
    const msgText = handle.text().replace(/\s+/g, ' ')
    assert.match(msgText, /公开留言/)
    assert.match(msgText, /暂无留言/)
    assert.match(msgText, /重试一封待发邮件/)

    // 切到“线索”：同样应真实挂载
    const clueTab = handle.nodes((node) => node.tag === 'button')
      .find((node) => memoryText(node).trim() === '线索')
    assert.ok(clueTab, '应存在“线索”页签')
    await clueTab.props.onClick({ preventDefault() {} })
    await flushRender(140)
    assert.deepEqual(handle.errors, [])
    assert.match(handle.text().replace(/\s+/g, ' '), /私密线索/)
  } finally {
    await handle.unmount()
  }
})

test('运行时渲染：无效授权（401）清空输入并提示授权无效；服务不可用提示不同且保留输入', async () => {
  // 401：授权无效
  const log401 = []
  const bad = await mountMemory('src/review/ModerationApp.vue', {}, makeModerationFetch(log401, { authFail: true }))
  try {
    await flushRender(20)
    const input = await submitTokenForm(bad, ADMIN_TOKEN)
    assert.deepEqual(bad.errors, [])
    const text = bad.text().replace(/\s+/g, ' ')
    assert.match(text, /管理员授权码无效或已过期/)
    assert.ok(!/授权已确认/.test(text), '401 后应回到授权关卡')
    assert.equal(input.value, '', '401 后输入框应清空')
    // 401 后仅有一次校验请求，未加载提案数据
    assert.equal(log401.length, 1)
  } finally {
    await bad.unmount()
  }

  // 网络错误：服务不可用（不是授权码错误），保留输入
  const offline = await mountMemory('src/review/ModerationApp.vue', {}, makeModerationFetch([], { offline: true }))
  try {
    await flushRender(20)
    const input = await submitTokenForm(offline, ADMIN_TOKEN)
    assert.deepEqual(offline.errors, [])
    const text = offline.text().replace(/\s+/g, ' ')
    assert.match(text, /无法连接管理服务/)
    assert.ok(!/授权码无效/.test(text), '网络错误不得误报授权码无效')
    assert.equal(input.value, ADMIN_TOKEN, '服务不可用时保留输入便于重试')
  } finally {
    await offline.unmount()
  }
})

