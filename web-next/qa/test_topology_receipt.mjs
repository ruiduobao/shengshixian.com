import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { runInNewContext } from 'node:vm'
import { computed, ref, watch, nextTick } from 'vue'
import { parse } from 'vue/compiler-sfc'

const { descriptor } = parse(readFileSync(new URL('../src/editor/TopologySubmit.vue', import.meta.url), 'utf8'))

function panel(fetch) {
  const changes = []
  const setup = descriptor.scriptSetup.content.replace(/^import .*$/gm, '')
  const state = runInNewContext(`${setup}\n;({ resetDraft, formOpen, source, email, username, success, succeededId, receipt, receiptError, receiptLoading, loadReceipt, retryReceipt })`, {
    computed, ref, watch, fetch,
    defineProps: () => ({ ops: [], original: [], features: [] }),
    defineExpose: () => {},
    defineEmits: () => (event, value) => { if (event === 'draft-change') changes.push(value) }
  })
  return { ...state, changes }
}

const response = (id, status = 'pending') => ({ ok: true, json: async () => ({ id, status, version: 0 }) })

test('提交成功收起表单后仍显示回执，保留联系信息不会触发未保存警告', async () => {
  const p = panel(async () => response('q-test'))
  p.formOpen.value = true
  p.source.value = '示例资料'
  p.username.value = '测试员'
  p.email.value = 'test@example.org'
  assert.equal(p.changes.at(-1), true)
  p.success.value = '已提交'
  p.succeededId.value = 'q-test'
  p.resetDraft(true)
  await nextTick()
  assert.equal(p.formOpen.value, false)
  assert.equal(p.changes.at(-1), false)
  assert.equal(p.success.value, '已提交')
  await p.retryReceipt()
  assert.equal(p.receipt.value.version, 0)
  const template = descriptor.template.content
  assert.ok(template.indexOf('</form>') >= 0 && template.indexOf('class="success-block"') > template.indexOf('</form>'))
  assert.match(template, /@click="retryReceipt">刷新状态/)
  p.source.value = '第二次修改'
  assert.equal(p.changes.at(-1), true)
})

test('旧回执迟到和返回错误编号时，不能覆盖另一份提案', async () => {
  let complete
  const p = panel(url => url.endsWith('old') ? new Promise(resolve => { complete = resolve }) : response('new'))
  p.succeededId.value = 'old'
  const pending = p.loadReceipt('old')
  p.resetDraft()
  p.succeededId.value = 'new'
  await p.loadReceipt('new')
  complete(response('old', 'approved'))
  await pending
  assert.equal(p.receipt.value.id, 'new')
  assert.equal(p.receipt.value.status, 'pending')
  p.succeededId.value = 'other'
  await p.loadReceipt('other')
  assert.equal(p.receipt.value, null)
  assert.ok(p.receiptError.value)
  assert.equal(p.receiptLoading.value, false)
})
