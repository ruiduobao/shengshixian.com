import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { parse, compileScript, compileTemplate } from '@vue/compiler-sfc'
import {
  buildPublicThreadForest,
  isPostedMessageAtTop,
  mergePublicItems,
  publicLoadFailureStatus
} from './public-threads.js'

const ROOT = fileURLToPath(new URL('../../', import.meta.url))

function flattenPublicThreads(forest) {
  const rows = []
  function visit(node, depth) {
    rows.push({ ...node, depth, replies: [] })
    for (const child of node.replies || []) visit(child, depth + 1)
  }
  for (const root of Array.isArray(forest) ? forest : []) visit(root, 0)
  return rows
}

function item(sourceKey, parentSourceKey, body, author, time) {
  return {
    sourceKey,
    body,
    author,
    time,
    source: '合成来源',
    parentSourceKey
  }
}

const flatFixture = [
  item('legacy:syn-root-a', null, '合成根甲', '合成署名甲', '2026-01-02 00:00'),
  item('legacy:syn-a1', 'legacy:syn-root-a', '合成回复甲一', '合成署名甲', '2026-01-02 00:02'),
  item('legacy:syn-a2', 'legacy:syn-root-a', '合成回复甲二', '合成署名甲', '2026-01-02 00:03'),
  item('legacy:syn-a2a', 'legacy:syn-a2', '合成深回复甲三', '合成署名甲', '2026-01-02 00:04'),
  item('legacy:syn-root-b', null, '合成根乙', '合成署名乙', '2026-01-01 00:00'),
  item('legacy:syn-b1', 'legacy:syn-root-b', '合成回复乙一', '合成署名乙', '2026-01-01 00:02'),
  item('legacy:syn-b1a', 'legacy:syn-b1', '合成深回复乙二', '合成署名乙', '2026-01-01 00:03'),
  item('legacy:syn-b1a1', 'legacy:syn-b1a', '合成深回复乙三', '合成署名乙', '2026-01-01 00:04'),
  item('legacy:syn-b1a1a', 'legacy:syn-b1a1', '合成最深回复乙四', '合成署名乙', '2026-01-01 00:05')
]

test('public-threads：顶层按时间严格倒序，第一屏即按 parentSourceKey 挂对父，含多层深回复', () => {
  const forest = buildPublicThreadForest(flatFixture)
  assert.equal(forest.length, 2)
  assert.equal(forest[0].sourceKey, 'legacy:syn-root-a')
  assert.equal(forest[1].sourceKey, 'legacy:syn-root-b')
  assert.deepEqual(forest[0].replies.map((node) => node.sourceKey), ['legacy:syn-a2', 'legacy:syn-a1'])
  assert.equal(forest[0].replyCount, 3)
  assert.equal(forest[0].replies[0].replies[0].sourceKey, 'legacy:syn-a2a')
  assert.equal(forest[0].replies[0].replyCount, 1)
  assert.equal(forest[1].replyCount, 4)
  const rows = flattenPublicThreads(forest)
  assert.deepEqual(rows.map((row) => [row.sourceKey, row.depth]), [
    ['legacy:syn-root-a', 0],
    ['legacy:syn-a2', 1],
    ['legacy:syn-a2a', 2],
    ['legacy:syn-a1', 1],
    ['legacy:syn-root-b', 0],
    ['legacy:syn-b1', 1],
    ['legacy:syn-b1a', 2],
    ['legacy:syn-b1a1', 3],
    ['legacy:syn-b1a1a', 4]
  ])
  const seen = new Set(rows.map((row) => row.sourceKey))
  assert.equal(rows.length, flatFixture.length)
  assert.equal(seen.size, flatFixture.length)
  for (const row of rows) {
    if (row.parentSourceKey) assert.ok(seen.has(row.parentSourceKey), '每条回复的父项必须在首屏树内')
  }
})

test('public-threads：分页合并按 sourceKey 去重；新留言按时间置顶；同时间稳定 tie-break', () => {
  const page1 = flatFixture.slice(0, 5)
  const page2 = flatFixture.slice(4) // 故意重叠 legacy:syn-root-b
  const merged = mergePublicItems(page1, page2)
  assert.equal(merged.length, flatFixture.length)
  assert.equal(new Set(merged.map((item) => item.sourceKey)).size, flatFixture.length)

  // 新留言/下一页合并不跳序：已有对象引用与顺序不变，新留言按时间置顶。
  const newMessage = item('legacy:syn-new-root', null, '合成最新留言', '合成署名丙', '2026-01-03 00:00')
  const reloaded = mergePublicItems(newMessage ? [newMessage] : [], merged)
  const forest = buildPublicThreadForest(reloaded)
  assert.equal(forest[0].sourceKey, 'legacy:syn-new-root')
  assert.deepEqual(forest.map((node) => node.sourceKey), [
    'legacy:syn-new-root', 'legacy:syn-root-a', 'legacy:syn-root-b'
  ])
  const rows = flattenPublicThreads(forest)
  const byKey = Object.fromEntries(rows.map((row) => [row.sourceKey, row]))
  assert.equal(byKey['legacy:syn-root-a'].author, '合成署名甲')
  assert.equal(byKey['legacy:syn-root-a'].time, '2026-01-02 00:00')
  assert.equal(byKey['legacy:syn-root-a'].body, '合成根甲')
  assert.equal(byKey['legacy:syn-b1a1a'].parentSourceKey, 'legacy:syn-b1a1')
  assert.equal(byKey['legacy:syn-b1a1a'].depth, 4)

  const tied = buildPublicThreadForest([
    item('legacy:syn-tie-x', null, '合成同时间甲', '合成署名丁', '2026-01-04 00:00'),
    item('legacy:syn-tie-y', null, '合成同时间乙', '合成署名丁', '2026-01-04 00:00')
  ])
  assert.deepEqual(tied.map((node) => node.sourceKey), ['legacy:syn-tie-x', 'legacy:syn-tie-y'])
})

test('public-threads：缺失父项与环数据不作为静默丢弃（防御性显示为根）', () => {
  const orphanRows = flattenPublicThreads(buildPublicThreadForest([
    item('legacy:syn-orphan', 'legacy:syn-missing-parent', '合成孤儿回复', '合成署名丙', '2026-01-01 00:10')
  ]))
  assert.equal(orphanRows.length, 1)
  assert.equal(orphanRows[0].sourceKey, 'legacy:syn-orphan')
  const cycleRows = flattenPublicThreads(buildPublicThreadForest([
    item('legacy:syn-cycle-a', 'legacy:syn-cycle-b', '合成环回复甲', '合成署名丁', '2026-01-01 00:11'),
    item('legacy:syn-cycle-b', 'legacy:syn-cycle-a', '合成环回复乙', '合成署名丁', '2026-01-01 00:12')
  ]))
  assert.equal(cycleRows.length, 2)
  assert.equal(new Set(cycleRows.map((row) => row.sourceKey)).size, 2)
})

test('PublicClueThread.vue：SFC 编译通过，递归 details 可收起且显示回复数，不渲染 sourceUrl/原链接', () => {
  const filename = `${ROOT}/src/clues/PublicClueThread.vue`
  const source = readFileSync(filename, 'utf8')
  const { descriptor, errors } = parse(source, { filename })
  assert.equal(errors.length, 0)
  assert.ok(descriptor.scriptSetup)
  assert.ok(descriptor.template)
  const script = compileScript(descriptor, { id: 'thread-test' })
  const template = compileTemplate({
    source: descriptor.template.content,
    filename,
    id: 'thread-test',
    compilerOptions: { bindingMetadata: script.bindings }
  })
  assert.equal(template.errors.length, 0, template.errors.map(String).join('\n'))
  assert.equal(source.includes('sourceUrl'), false)
  assert.equal(source.includes('原链接'), false)
  assert.equal(source.includes('查看原链接'), false)
  assert.equal(source.includes('v-html'), false)
  assert.match(source, /<details v-if="item\.replies && item\.replies\.length" class="public-clue-replies">/)
  assert.match(source, /<summary class="public-clue-replies__summary">\{\{ item\.replyCount \}\} 条回复<\/summary>/)
  assert.match(source, /<ul class="public-clue-reply-list">/)
  assert.equal(/\sopen\s*=/.test(source), false)
})


test('public-threads：刷新失败保留旧列表状态；POST sourceKey 在首屏顶层出现即确认成功', () => {
  assert.equal(publicLoadFailureStatus(true), 'ready')
  assert.equal(publicLoadFailureStatus(false), 'error')
  const posted = 'message:syn-new'
  assert.equal(isPostedMessageAtTop([
    { sourceKey: posted, parentSourceKey: null },
    { sourceKey: 'legacy:syn-root-a', parentSourceKey: null }
  ], posted), true)
  assert.equal(isPostedMessageAtTop([
    { sourceKey: 'legacy:syn-root-a', parentSourceKey: null },
    { sourceKey: posted, parentSourceKey: null }
  ], posted), true)
  assert.equal(isPostedMessageAtTop([
    { sourceKey: 'legacy:syn-root-a', parentSourceKey: null },
    { sourceKey: posted, parentSourceKey: 'legacy:syn-root-a' }
  ], posted), false)
  assert.equal(isPostedMessageAtTop([{ sourceKey: 'legacy:syn-root-a', parentSourceKey: null }], posted), false)
  assert.equal(isPostedMessageAtTop([], posted), false)
  assert.equal(isPostedMessageAtTop([{ sourceKey: posted, parentSourceKey: null }], ''), false)
})

test('public-threads：同刻两条新根按 UTC 排序后刚发帖排第2仍判首屏已更新', () => {
  const posted = 'message:syn-same-time-2'
  const firstScreen = [
    { sourceKey: 'message:syn-same-time-1', parentSourceKey: null, time: '2026-12-20T00:00:00.000Z' },
    { sourceKey: posted, parentSourceKey: null, time: '2026-12-20T00:00:00.000Z' }
  ]
  assert.equal(isPostedMessageAtTop(firstScreen, posted), true)
  assert.equal(isPostedMessageAtTop([
    { sourceKey: 'message:syn-same-time-1', parentSourceKey: null },
    { sourceKey: 'legacy:syn-reply', parentSourceKey: 'message:syn-same-time-1' },
    { sourceKey: posted, parentSourceKey: null }
  ], posted), true)
})
