<script setup>
import { computed, ref, watch } from 'vue'
import GuestContact from '../components/GuestContact.vue'
import { validateGuestContact } from '../components/GuestContact.vue'
import { sanitizePublicMessage } from '../publicErrors.js'

/*
 * 边界修改提交面板（匿名，无需登录）。
 *   POST /api/topology：顶层带 username/email，返回 { id, status:'pending' }
 *   GET  /api/v1/contributions/:id：公开回执，按 id 查状态
 * 提交只进入待复核队列，不改拓扑正式数据；联系方式只存在组件内存。
 */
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
const username = ref('')
const email = ref('')
const busy = ref(false)
const error = ref('')
const success = ref('')
const succeededId = ref('')
const receipt = ref(null)
const receiptLoading = ref(false)
const receiptError = ref('')
const conflict = ref(false)
const conflictDetail = ref('')
const formOpen = ref(false)
watch([source, reason, username, email], () => {
  emit('draft-change', Boolean(source.value || reason.value || username.value || email.value))
}, { flush: 'sync' })
watch(busy, value => emit('busy-change', value), { flush: 'sync' })
function resetDraft(keepSuccess = false) {
  source.value = ''; reason.value = ''; error.value = ''
  // 联系方式不随切换清空：避免用户在同一个会话里反复重填；仍只驻留内存。
  if (!keepSuccess) {
    receiptLoading.value = false
    success.value = ''; succeededId.value = ''; receipt.value = null; receiptError.value = ''
  }
  conflict.value = false; conflictDetail.value = ''; formOpen.value = false
  // 重置后仅保留内存中的联系方式，不能把它们当作未提交的修改。
  emit('draft-change', false)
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

function formatLocalTime(value) {
  if (!value) return '时间未知'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return String(value)
  const pad = number => String(number).padStart(2, '0')
  return `${date.getMonth() + 1} 月 ${date.getDate()} 日 ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

/*
 * 回执状态：pending/advised/approved/rejected 为审核队列内部状态；
 * triaged/adopted 为旧 009 公开口径。approved 只代表人工批准，仍待发布。
 */
const STATUS_LABELS = {
  pending: '待复核',
  advised: '已收到审核意见',
  approved: '已批准 · 待发布',
  triaged: '已转审核',
  adopted: '已发布',
  accepted: '已采纳',
  rejected: '未采纳'
}
function statusLabel(status) {
  return status ? STATUS_LABELS[status] || `状态：${status}` : '待复核'
}

const KIND_LABELS = { attribute: '属性修订', geometry: '边界几何', topology: '边界拓扑', message: '留言' }
function kindLabel(kind) {
  return kind ? KIND_LABELS[kind] || String(kind) : '—'
}

function versionText(value) {
  // version 0 是合法初始版本，不能用 falsy 判断吞掉；null/空值不当作 0。
  if (value === null || value === undefined || value === '') return '—'
  const numeric = typeof value === 'number' ? value : Number(value)
  return Number.isSafeInteger(numeric) && numeric >= 0 ? String(numeric) : '—'
}

/* 最小回执 {id,status,kind,version,createdAt,updatedAt}：只读这些字段，不读正文。 */
function normalizeReceipt(payload) {
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) return null
  const id = payload.id === null || payload.id === undefined ? '' : String(payload.id).trim()
  if (!id) return null
  const rawVersion = payload.version
  const numericVersion = rawVersion === null || rawVersion === undefined || rawVersion === ''
    ? null
    : (Number.isSafeInteger(Number(rawVersion)) && Number(rawVersion) >= 0 ? Number(rawVersion) : null)
  return {
    id,
    status: typeof payload.status === 'string' ? payload.status.trim() : '',
    kind: typeof payload.kind === 'string' ? payload.kind.trim() : '',
    version: numericVersion,
    createdAt: payload.createdAt === null || payload.createdAt === undefined ? '' : String(payload.createdAt),
    updatedAt: payload.updatedAt === null || payload.updatedAt === undefined ? '' : String(payload.updatedAt)
  }
}

async function loadReceipt(id) {
  const key = id === null || id === undefined ? '' : String(id).trim()
  if (!key) return
  receiptLoading.value = true
  receiptError.value = ''
  try {
    const response = await fetch(`/api/v1/contributions/${encodeURIComponent(key)}`, {
      headers: { Accept: 'application/json' },
      cache: 'no-store',
      credentials: 'same-origin'
    })
    let data = null
    try { data = await response.json() } catch { data = null }
    if (!response.ok) throw new Error(sanitizePublicMessage(data?.error, '回执暂不可用，可稍后重查。'))
    if (succeededId.value !== key) return
    const next = normalizeReceipt(data)
    receipt.value = next?.id === key ? next : null
    if (!receipt.value) receiptError.value = '回执内容无法确认，可稍后按提案编号重查。'
  } catch (err) {
    if (succeededId.value !== key) return
    receipt.value = null
    receiptError.value = err?.message || '回执暂不可用，可稍后按提案编号重查。'
  } finally {
    if (succeededId.value === key) receiptLoading.value = false
  }
}
async function retryReceipt() {
  if (!succeededId.value || receiptLoading.value) return
  await loadReceipt(succeededId.value)
}

async function submit() {
  if (busy.value) return
  error.value = ''
  success.value = ''
  succeededId.value = ''
  receiptLoading.value = false
  receipt.value = null
  receiptError.value = ''
  conflict.value = false
  conflictDetail.value = ''
  if (!props.ops.length) { error.value = '暂无待保存的修改，请先在地图上完成编辑。'; return }
  if (!source.value.trim() || !reason.value.trim()) { error.value = '请填写依据和修改理由。'; return }
  const contact = validateGuestContact({ username: username.value, email: email.value })
  if (!contact.ok) { error.value = `请检查联系方式：${contact.message}`; return }
  const versions = Object.create(null)
  for (const feature of props.original) {
    const id = featureId(feature)
    if (id !== undefined && id !== null && id !== '') versions[String(id)] = feature?.properties?.version ?? 0
  }
  const payload = {
    year: props.year, level: props.level, province: props.level === 'province' ? 'all' : props.province,
    selectedId: props.selectedId, ops: props.ops, versions,
    reason: reason.value.trim(), source: source.value.trim(),
    username: contact.username, email: contact.email
  }
  busy.value = true
  try {
    const response = await fetch('/api/topology', {
      method: 'POST', credentials: 'same-origin',
      headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    })
    let data = null
    try { data = await response.json() } catch { /* 非 JSON 错误体不展示 */ }
    if (response.status === 409) {
      conflict.value = true
      const rawConflict = typeof data?.error === 'string' && data.error
        && !/\/api\/|HTTP\s*\d|version|scope/i.test(data.error)
        ? data.error
        : ''
      conflictDetail.value = sanitizePublicMessage(rawConflict, '相关地区已被其他提案更新。')
      return
    }
    if (!response.ok) {
      const rawError = typeof data?.error === 'string' && data.error
        && !/\/api\/|HTTP\s*\d|version|scope/i.test(data.error)
        ? data.error
        : ''
      throw new Error(sanitizePublicMessage(rawError, '提交失败，请稍后重试。'))
    }
    if (!data || data.id == null || data.id === '' || data.status !== 'pending') {
      throw new Error('提交响应格式不正确，请先确认提交记录，避免重复提交。')
    }
    succeededId.value = String(data.id)
    success.value = `提案 #${succeededId.value} 已提交，等待复核。审核通过前不影响正式数据。`
    emit('submitted', data)
    loadReceipt(succeededId.value)
  } catch (err) {
    error.value = err?.message || '无法连接服务，请稍后重试；当前草稿已保留。'
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <section ref="root" class="topology-submit" tabindex="-1" aria-labelledby="topology-submit-title">
    <p v-if="ops.length || !success" class="submit-kicker">第 1 步 · 核对改动</p>
    <h2 id="topology-submit-title">提交修改</h2>
    <p v-if="ops.length || !success" class="save-count">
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
    <p v-else-if="!success" class="hint">当前没有地区发生变化。</p>

    <p v-if="level === 'province'" class="hint">省级边界调整请<a href="/clues/">提交线索</a>。地级、县级可提交共享边界修改。</p>
    <button v-else-if="!formOpen && (ops.length || !success)" type="button" class="open-submit" :disabled="!ops.length" @click="open">
      {{ ops.length ? '下一步：填写依据并提交' : '先完成地图修改' }}
    </button>
    <form v-else-if="formOpen" @submit.prevent="submit">
      <div class="step-head">
        <p class="submit-kicker">第 2 步 · 填写依据、原因与联系方式</p>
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
      <GuestContact
        id-prefix="topology-contact"
        v-model:username="username"
        v-model:email="email"
        :disabled="busy"
      />
      <p class="hint">提交后由审核人员复核，通过前不会影响正式数据；邮箱仅用于私下回复。</p>
      <div v-if="conflict" class="conflict" role="alert">
        <strong>本次提交未成功：这个地区刚被其他人改过，草稿已保留。</strong>
        <span>{{ conflictDetail }}</span>
        <span>你的改动与填写内容仍完整保留在地图和本表单中。请核对后再次提交；刷新页面或切换年份/省份会清除草稿。</span>
      </div>
      <p v-else-if="error" class="error" role="alert">{{ error }}</p>
      <button type="submit" :disabled="busy || !ops.length">{{ busy ? '提交中…' : '提交修改，等待审核' }}</button>
    </form>
    <div v-if="success" class="success-block" role="status">
      <p class="success">{{ success }}</p>
      <div class="receipt">
        <p class="receipt__title">提交回执</p>
        <a href="/clues/#proposal-receipt">保存编号后可随时查询进度</a>
        <button v-if="receipt && !receiptError" type="button" class="link-btn" :disabled="receiptLoading" @click="retryReceipt">刷新状态</button>
        <p v-if="receiptLoading" class="receipt__state">正在读取提案状态…</p>
        <p v-else-if="receiptError" class="receipt__state receipt__state--error">
          {{ receiptError }}
          <button type="button" class="link-btn" @click="retryReceipt">重查</button>
        </p>
        <dl v-else-if="receipt" class="receipt__fields">
          <div><dt>提案编号</dt><dd class="mono">{{ receipt.id }}</dd></div>
          <div><dt>状态</dt><dd>{{ statusLabel(receipt.status) }}</dd></div>
          <div v-if="receipt.kind"><dt>类型</dt><dd>{{ kindLabel(receipt.kind) }}</dd></div>
          <div><dt>版本</dt><dd>{{ versionText(receipt.version) }}</dd></div>
          <div><dt>提交时间</dt><dd>{{ formatLocalTime(receipt.createdAt) }}</dd></div>
          <div v-if="receipt.updatedAt && receipt.updatedAt !== receipt.createdAt"><dt>更新时间</dt><dd>{{ formatLocalTime(receipt.updatedAt) }}</dd></div>
        </dl>
        <p v-if="receipt" class="receipt__note">“已批准”仅表示人工通过审核，发布仍由后台单独执行，届时才会修改正式数据。</p>
        <p v-else class="receipt__state">提交已受理，可按提案编号稍后重查状态。</p>
      </div>
    </div>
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
.success-block { display: grid; gap: 6px; }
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
.receipt { display: grid; gap: 5px; padding: 10px 12px; border: 1px solid #dce7e3; border-radius: var(--radius-card); background: #f8fbfa; }
.receipt__title { margin: 0; font-size: 11px; font-weight: 700; letter-spacing: 0.12em; color: #085a55; }
.receipt__state { margin: 0; font-size: 12.5px; line-height: 1.6; color: #61757a; }
.receipt__state--error { color: #a32929; }
.receipt__note { margin: 4px 0 0; font-size: 11.5px; line-height: 1.55; color: #61757a; }
.receipt__fields { display: grid; gap: 4px; margin: 0; font-size: 13px; line-height: 1.6; }
.receipt__fields > div { display: grid; grid-template-columns: 72px minmax(0, 1fr); gap: 8px; }
.receipt__fields dt { color: #61757a; font-weight: 600; }
.receipt__fields dd { margin: 0; overflow-wrap: anywhere; }
.link-btn { padding: 0; border: 0; background: transparent; color: inherit; font: inherit; text-decoration: underline; cursor: pointer; }
@media (max-width: 600px) { .topology-submit { padding: 14px; } button { width: 100%; } }
</style>
