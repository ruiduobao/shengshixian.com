<script setup>
import { ref, watch, onMounted, onBeforeUnmount } from 'vue'

const openOnLoad = typeof window !== 'undefined' && window.location?.hash === '#proposal-receipt'
const panel = ref(null)
onMounted(() => {
  if (openOnLoad) panel.value?.scrollIntoView({ block: 'start' })
})

const id = ref('')
const message = ref('')
const busy = ref(false)
const labels = new Map([
  ['pending', '等待审核'], ['advised', '已收到审核意见'], ['triaged', '已审阅，尚未发布'],
  ['approved', '审核已通过，发布另行确认'], ['rejected', '未采纳'], ['adopted', '已发布']
])
let active
function cancel() {
  active?.abort()
  active = null
  busy.value = false
  message.value = ''
}
watch(id, cancel, { flush: 'sync' })
onBeforeUnmount(cancel)

async function lookup() {
  if (busy.value) return
  const key = id.value.trim().toLowerCase()
  if (!/^(?:q-)?[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(key)) {
    message.value = '请填写完整的提案编号。私密线索编号只能用作提交凭证。'
    return
  }
  const controller = new AbortController()
  active = controller
  busy.value = true
  message.value = ''
  const timer = setTimeout(() => controller.abort(), 12000)
  try {
    const response = await fetch(`/api/v1/contributions/${key}`, {
      signal: controller.signal, credentials: 'omit', cache: 'no-store', redirect: 'error',
      headers: { Accept: 'application/json' }
    })
    if (active !== controller) return
    if (response.status === 404) {
      message.value = '未找到提案，请核对编号和提交站点。'
      return
    }
    if (!response.ok) throw new Error()
    const result = await response.json()
    if (active !== controller) return
    if (result?.id !== key || !labels.has(result.status)) throw new Error()
    message.value = labels.get(result.status)
  } catch {
    if (active === controller) message.value = '暂时无法读取回执，请稍后再查。'
  } finally {
    clearTimeout(timer)
    if (active === controller) {
      active = null
      busy.value = false
    }
  }
}
</script>

<template>
  <details ref="panel" id="proposal-receipt" class="lookup" :open="openOnLoad">
    <summary>查询修改提案进度</summary>
    <form @submit.prevent="lookup">
      <label for="contribution-code">提案编号</label>
      <input id="contribution-code" v-model="id" autocomplete="off" spellcheck="false" maxlength="64" placeholder="粘贴提交后显示的完整编号" />
      <button type="submit" :disabled="busy">{{ busy ? '查询中…' : '查询' }}</button>
    </form>
    <p role="status">{{ message || '可查属性、边界和 API 贡献提案。公开留言和私密线索不在此列。' }}</p>
  </details>
</template>

<style scoped>
.lookup { margin: 14px 0; border: 1px solid #d8e2de; border-radius: 10px; background: #fff; color: #173747; scroll-margin-top: 88px; }
summary { padding: 14px 18px; cursor: pointer; color: #085a55; font-weight: 600; }
form { margin: 0 18px; display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 8px; }
label { grid-column: 1 / -1; font-size: 14px; }
input, button { min-height: 44px; border-radius: 6px; padding: 0 12px; font: inherit; }
input { min-width: 0; border: 1px solid #abc1bb; }
button { background: #086861; border: 0; color: white; cursor: pointer; }
p { margin: 10px 18px 16px; font-size: 13px; line-height: 1.6; }
</style>
