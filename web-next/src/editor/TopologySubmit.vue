<script setup>
import { computed, ref } from 'vue'
import { fetchSession } from '../review/api.js'

const props = defineProps({
  year: { type: [String, Number], required: true },
  level: { type: String, required: true },
  province: { type: [String, Number], default: '' },
  selectedId: { type: [String, Number], default: '' },
  ops: { type: Array, default: () => [] },
  features: { type: Array, default: () => [] },
  original: { type: Array, default: () => [] }
})
const emit = defineEmits(['submitted'])
const source = ref('')
const reason = ref('')
const busy = ref(false)
const error = ref('')
const success = ref('')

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

async function submit() {
  if (busy.value) return
  error.value = ''
  success.value = ''
  if (!props.ops.length) { error.value = '请先完成拓扑编辑。'; return }
  if (!source.value.trim() || !reason.value.trim()) { error.value = '请填写依据和修改理由。'; return }
  const versions = Object.create(null)
  for (const feature of props.original) {
    const id = featureId(feature)
    if (id !== undefined && id !== null && id !== '') versions[String(id)] = feature?.properties?.version ?? 0
  }
  const payload = {
    year: props.year, level: props.level, province: props.province,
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
    if (response.status === 409) throw new Error('版本冲突：相关对象已更新。请保留草稿，重新加载最新图层并核对修改后再提交。')
    if (response.status === 401 || response.status === 403) throw new Error('登录已过期或无提交权限，请重新登录后重试；当前草稿已保留。')
    if (!response.ok) throw new Error(typeof data?.error === 'string' ? data.error : `提交失败（HTTP ${response.status}），请重试。`)
    if (!data || data.id == null || data.status !== 'pending') throw new Error('提交响应格式不正确，请先确认提交记录，避免重复提交。')
    success.value = `提案 #${data.id} 已提交，等待复核。`
    emit('submitted', data)
  } catch (err) {
    error.value = err?.message || '无法连接服务，请稍后重试；当前草稿已保留。'
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <section class="topology-submit" aria-labelledby="topology-submit-title">
    <h2 id="topology-submit-title">提交拓扑修订</h2>
    <p>受影响对象（{{ affected.length }}）</p>
    <ul v-if="affected.length" class="affected">
      <li v-for="item in affected" :key="item.id">{{ item.name }} <span v-if="item.name !== item.id">（{{ item.id }}）</span> · {{ item.change }}</li>
    </ul>
    <p v-else class="hint">当前没有检测到对象变化。</p>
    <form @submit.prevent="submit">
      <label>依据 <input v-model="source" required maxlength="200" placeholder="填写资料来源或依据" :disabled="busy"></label>
      <label>修改理由 <textarea v-model="reason" required maxlength="1000" rows="3" placeholder="说明修改原因" :disabled="busy"></textarea></label>
      <p v-if="error" class="error" role="alert">{{ error }}</p>
      <p v-if="success" class="success" role="status">{{ success }}</p>
      <button type="submit" :disabled="busy || !ops.length">{{ busy ? '提交中…' : '提交待复核' }}</button>
    </form>
  </section>
</template>

<style scoped>
.topology-submit { padding: 18px; border: 1px solid #dce7e3; border-radius: 8px; background: #fff; color: #173747; }
h2 { font-size: 18px; margin: 0 0 12px; }
p { margin: 10px 0; }
.affected { max-height: 180px; overflow: auto; padding-left: 22px; overflow-wrap: anywhere; }
.hint { color: #61757a; }
form { display: grid; gap: 12px; }
label { display: grid; gap: 6px; font-weight: 600; }
input, textarea { box-sizing: border-box; width: 100%; padding: 10px; border: 1px solid #b8cbc6; border-radius: 5px; font: inherit; }
textarea { resize: vertical; }
button { justify-self: start; padding: 10px 18px; border: 0; border-radius: 5px; background: #087f78; color: #fff; font: inherit; cursor: pointer; }
button:disabled { opacity: .55; cursor: not-allowed; }
.error { color: #a32929; overflow-wrap: anywhere; }
.success { color: #08704d; }
@media (max-width: 600px) { .topology-submit { padding: 14px; } button { width: 100%; } }
</style>
