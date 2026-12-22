<script setup>
import { computed, ref, watch } from 'vue'
import { fetchSession } from '../review/api.js'
import { sanitizePublicMessage } from '../publicErrors.js'

const props = defineProps({
  year: { type: [String, Number], required: true },
  level: { type: String, required: true },
  province: { type: [String, Number], default: '' },
  selectedId: { type: [String, Number], default: '' },
  ops: { type: Array, default: () => [] },
  features: { type: Array, default: () => [] },
  original: { type: Array, default: () => [] }
})
const emit = defineEmits(['submitted', 'draft-change', 'busy-change'])
const source = ref('')
const reason = ref('')
const busy = ref(false)
const error = ref('')
const success = ref('')
const conflict = ref(false)
const conflictDetail = ref('')
const formOpen = ref(false)
watch([source, reason], () => emit('draft-change', Boolean(source.value || reason.value)), { flush: 'sync' })
watch(busy, value => emit('busy-change', value), { flush: 'sync' })
function resetDraft(keepSuccess = false) {
  source.value = ''; reason.value = ''; error.value = ''; if (!keepSuccess) success.value = ''; conflict.value = false; conflictDetail.value = ''; formOpen.value = false
}
function open() {
  if (props.ops.length) formOpen.value = true
}
watch(() => props.ops.length, length => { if (!length) formOpen.value = false })

function featureId(feature) {
  return feature?.properties?.featureId ?? feature?.id ?? feature?.properties?.id
}
const affected = computed(() => {
  const before = new Map(props.original.map(f => [String(featureId(f) ?? ''), f]))
  const after = new Map(props.features.map(f => [String(featureId(f) ?? ''), f]))
  const ids = new Set([...before.keys(), ...after.keys()])
  ids.delete('')
  return [...ids].filter(id => JSON.stringify(before.get(id)) !== JSON.stringify(after.get(id))).map(id => {
    const current = after.get(id)
    const previous = before.get(id)
    const feature = current || previous
    return { id, name: feature?.properties?.name || id, change: !previous ? '新增' : !current ? '删除' : '修改' }
  })
})

/* 参考 OSM iD 保存面板：待保存数、操作摘要、受影响地区在提交前一次性呈现。 */
const OP_LABELS = { move: '拖动边界点', insert: '增加边界点', delete: '删除边界点', split: '分割地区' }
const opSummary = computed(() => {
  const counts = new Map()
  for (const op of props.ops) {
    const label = OP_LABELS[op?.type] || String(op?.type || '未知操作')
    counts.set(label, (counts.get(label) || 0) + 1)
  }
  return [...counts].map(([label, count]) => ({ label, count }))
})
const changeCounts = computed(() => {
  const counts = { 新增: 0, 修改: 0, 删除: 0 }
  for (const item of affected.value) if (item.change in counts) counts[item.change] += 1
  return counts
})

/* 供父级“保存”入口定位：ref 指向本组件时也可直接调用原生定位方法。 */
const root = ref(null)
defineExpose({
  focus: options => root.value?.focus(options),
  scrollIntoView: arg => root.value?.scrollIntoView(arg),
  resetDraft,
  open
})

async function submit() {
  if (busy.value) return
  error.value = ''
  success.value = ''
  conflict.value = false
  conflictDetail.value = ''
  if (!props.ops.length) { error.value = '暂无待保存的修改，请先在地图上完成编辑。'; return }
  if (!source.value.trim() || !reason.value.trim()) { error.value = '请填写依据和修改理由。'; return }
  const versions = Object.create(null)
  for (const feature of props.original) {
    const id = featureId(feature)
    if (id !== undefined && id !== null && id !== '') versions[String(id)] = feature?.properties?.version ?? 0
  }
  const payload = {
    year: props.year, level: props.level, province: props.level === 'province' ? 'all' : props.province,
    selectedId: props.selectedId, ops: props.ops, versions,
    reason: reason.value.trim(), source: source.value.trim()
  }
  busy.value = true
  try {
    const session = await fetchSession()
    if (session.mode === 'error') throw new Error(session.message || '无法确认登录状态，请稍后重试。')
    if (session.mode === 'cloud' && !session.authenticated) throw new Error('请先通过 Access 登录后重试；当前草稿已保留。')
    const response = await fetch('/api/topology', {
      method: 'POST', credentials: 'same-origin',
      headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    })
    let data = null
    try { data = await response.json() } catch { /* 登录页或非 JSON 错误 */ }
    if (response.status === 409) {
      conflict.value = true
      const rawConflict = typeof data?.error === 'string' && data.error
        && !/\/api\/|HTTP\s*\d|version|scope/i.test(data.error)
        ? data.error
        : ''
      conflictDetail.value = sanitizePublicMessage(rawConflict, '相关地区已被其他提案更新。')
      return
    }
    if (response.status === 401 || response.status === 403) throw new Error('登录已过期或无提交权限，请重新登录后重试；当前草稿已保留。')
    if (!response.ok) {
      const rawError = typeof data?.error === 'string' && data.error
        && !/\/api\/|HTTP\s*\d|version|scope/i.test(data.error)
        ? data.error
        : ''
      throw new Error(sanitizePublicMessage(rawError, '提交失败，请稍后重试。'))
    }
    if (!data || data.id == null || data.status !== 'pending') throw new Error('提交响应格式不正确，请先确认提交记录，避免重复提交。')
    success.value = `提案 #${data.id} 已提交，等待复核。审核通过前不影响正式数据。`
    emit('submitted', data)
  } catch (err) {
    error.value = err?.message || '无法连接服务，请稍后重试；当前草稿已保留。'
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <section ref="root" class="topology-submit" tabindex="-1" aria-labelledby="topology-submit-title">
    <p class="submit-kicker">第 1 步 · 核对改动</p>
    <h2 id="topology-submit-title">提交修改</h2>
    <p class="save-count">
      <template v-if="ops.length">已做 <strong>{{ ops.length }}</strong> 处改动 · 涉及 <strong>{{ affected.length }}</strong> 个地区</template>
      <template v-else>还没有修改，先在地图上调整边界</template>
    </p>
    <ul v-if="opSummary.length" class="op-summary" aria-label="改动类型">
      <li v-for="item in opSummary" :key="item.label">{{ item.label }} ×{{ item.count }}</li>
    </ul>
    <details v-if="affected.length" class="affected-details">
      <summary>
        涉及地区（{{ affected.length }} 个）：<strong>{{ changeCounts.新增 }}</strong> 新增 · <strong>{{ changeCounts.修改 }}</strong> 修改 · <strong>{{ changeCounts.删除 }}</strong> 删除
      </summary>
      <ul class="affected">
        <li v-for="item in affected" :key="item.id">
          <span class="badge" :data-change="item.change">{{ item.change }}</span>{{ item.name }}
          <span v-if="item.name !== item.id" class="fid">（{{ item.id }}）</span>
        </li>
      </ul>
    </details>
    <p v-else class="hint">当前没有地区发生变化。</p>

    <button v-if="!formOpen" type="button" class="open-submit" :disabled="!ops.length" @click="open">
      {{ ops.length ? '下一步：填写依据并提交' : '先完成地图修改' }}
    </button>
    <form v-else @submit.prevent="submit">
      <div class="step-head">
        <p class="submit-kicker">第 2 步 · 填写依据与原因</p>
        <button type="button" class="collapse-submit" @click="formOpen = false">收起</button>
      </div>
      <label>
        修改依据（必填）<span class="optional">最多 200 字</span>
        <input v-model="source" required maxlength="200" placeholder="例如：民政部公告链接、年鉴页码或资料说明" :disabled="busy">
      </label>
      <label>
        为什么这样改？（必填）<span class="optional">最多 1000 字</span>
        <textarea v-model="reason" required maxlength="1000" rows="3" placeholder="简单说明原因，方便审核人员理解" :disabled="busy"></textarea>
      </label>
      <p class="hint">提交后由审核人员复核，通过前不会影响正式数据。</p>
      <div v-if="conflict" class="conflict" role="alert">
        <strong>本次提交未成功：这个地区刚被其他人改过，草稿已保留。</strong>
        <span>{{ conflictDetail }}</span>
        <span>你的改动与填写内容仍完整保留在地图和本表单中。请核对后再次提交；刷新页面或切换年份/省份会清除草稿。</span>
      </div>
      <p v-else-if="error" class="error" role="alert">{{ error }}</p>
      <p v-if="success" class="success" role="status">{{ success }}</p>
      <button type="submit" :disabled="busy || !ops.length">{{ busy ? '提交中…' : '提交修改，等待审核' }}</button>
    </form>
  </section>
</template>

<style scoped>
.topology-submit { padding: 18px; border: 1px solid #dce7e3; border-radius: var(--radius-card); background: #fff; color: #173747; }
h2 { font-size: 18px; margin: 0 0 12px; }
p { margin: 10px 0; }
.save-count { color: #35565c; }
.save-count strong, .affected-head strong { color: #085a55; font-size: 1.1em; }
.op-summary { list-style: none; display: flex; flex-wrap: wrap; gap: 6px; padding: 0; margin: 8px 0; }
.op-summary li { padding: 2px 10px; background: #eef6f3; border-radius: var(--radius-pill); font-size: 13px; }
.affected { max-height: 180px; overflow: auto; padding-left: 4px; list-style: none; margin: 8px 0; overflow-wrap: anywhere; }
.affected li { margin: 4px 0; line-height: 1.5; }
.fid { color: #61757a; }
.badge { display: inline-block; margin-right: 6px; padding: 1px 7px; border-radius: var(--radius-pill); font-size: 12px; background: #eef2f1; }
.badge[data-change="新增"] { background: #e5f4ec; color: #08704d; }
.badge[data-change="修改"] { background: #fdf3e0; color: #8a4c08; }
.badge[data-change="删除"] { background: #fbe9e9; color: #a32929; }
.hint { color: #61757a; }
form { display: grid; gap: 12px; }
label { display: grid; gap: 6px; font-weight: 600; }
input, textarea { box-sizing: border-box; width: 100%; padding: 10px; border: 1px solid #b8cbc6; border-radius: var(--radius-control); font: inherit; }
textarea { resize: vertical; }
button { justify-self: start; padding: 10px 18px; border: 0; border-radius: var(--radius-control); background: #087f78; color: #fff; font: inherit; cursor: pointer; }
button:disabled { opacity: .55; cursor: not-allowed; }
.error { color: #a32929; overflow-wrap: anywhere; }
.success { color: #08704d; overflow-wrap: anywhere; }
.conflict { display: grid; gap: 4px; padding: 10px 12px; border: 1px solid #e0b4b4; background: #fdf2f2; border-radius: var(--radius-card); color: #7a1f1f; overflow-wrap: anywhere; }
.submit-kicker { margin: 0 0 4px; font-size: 11px; font-weight: 700; letter-spacing: 0.12em; color: #085a55; }
.submit-count { font-size: 12px; color: #61757a; }
.affected-details { margin: 8px 0; font-size: 13px; }
.affected-details summary { cursor: pointer; color: #085a55; font-weight: 600; line-height: 1.6; }
.affected-details[open] summary { margin-bottom: 6px; }
.affected-details .affected { margin: 4px 0 0; }
.open-submit { width: 100%; }
.step-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
.collapse-submit { padding: 4px 8px; border: 0; background: transparent; color: #085a55; font: inherit; font-size: 12px; text-decoration: underline; cursor: pointer; justify-self: auto; }
.optional { margin-left: 6px; font-size: 11px; font-weight: 500; color: #61757a; }
.hint { font-size: 12.5px; }
@media (max-width: 600px) { .topology-submit { padding: 14px; } button { width: 100%; } }
</style>
