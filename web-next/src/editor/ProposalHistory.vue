<script setup>
/*
 * 提案历史与状态展示（只读）。
 * 数据来自 GET /api/proposals?year=&featureId=，按服务端返回顺序展示。
 */

const props = defineProps({
  proposals: { type: Array, default: () => [] },
  loading: { type: Boolean, default: false },
  error: { type: String, default: '' },
  cloudMode: { type: Boolean, default: false }
})

defineEmits(['refresh'])

const FIELD_LABELS = {
  name: '名称',
  code: '代码',
  note: '备注',
  geometry: '边界几何'
}

const STATUS_LABELS = {
  pending: '待复核',
  accepted: '已采纳',
  approved: '已采纳',
  rejected: '未采纳',
  needs_info: '需补充'
}

function fieldLabel(field) {
  return FIELD_LABELS[field] || field || '未知字段'
}

function statusLabel(status) {
  if (!status) return '未知状态'
  return STATUS_LABELS[status] || `状态：${status}`
}

function statusTone(status) {
  if (status === 'pending') return 'pending'
  if (status === 'accepted' || status === 'approved') return 'accepted'
  if (status === 'rejected') return 'rejected'
  if (status === 'needs_info') return 'info'
  return 'neutral'
}

function geometrySummary(text) {
  if (typeof text !== 'string' || !text) return '—'
  try {
    const geometry = JSON.parse(text)
    if (!geometry || typeof geometry !== 'object') throw new Error('invalid')
    let polygons
    if (geometry.type === 'Polygon') polygons = [geometry.coordinates]
    else if (geometry.type === 'MultiPolygon') polygons = geometry.coordinates
    else throw new Error('invalid')
    let positions = 0
    let rings = 0
    for (const polygon of polygons || []) {
      if (!Array.isArray(polygon)) continue
      for (const ring of polygon) {
        if (!Array.isArray(ring)) continue
        rings += 1
        positions += ring.length
      }
    }
    return `完整边界几何建议 · ${geometry.type} · ${rings} 个环 / ${positions} 个坐标点（仅建议）`
  } catch (error) {
    const clipped = text.length > 80 ? `${text.slice(0, 80)}…` : text
    return clipped
  }
}

function displayValue(field, value) {
  if (value === null || value === undefined || value === '') {
    if (field === 'geometry') return '（原始边界未复制到提案）'
    return '（无记录）'
  }
  if (field === 'geometry') return geometrySummary(String(value))
  return String(value)
}

function isGeometryField(field) {
  return field === 'geometry'
}

function pad(value) {
  return String(value).padStart(2, '0')
}

function formatTime(value) {
  if (!value) return '时间未知'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return String(value)
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

function proposalId(proposal) {
  return proposal && proposal.id !== undefined && proposal.id !== null ? `#${proposal.id}` : '#—'
}

function proposalSource(proposal) {
  return proposal && proposal.source ? String(proposal.source) : '—'
}

function proposalReason(proposal) {
  return proposal && proposal.reason ? String(proposal.reason) : '—'
}
</script>

<template>
  <section class="history panel" aria-labelledby="history-title">
    <header class="history__head">
      <div>
        <p class="panel__kicker">提交记录</p>
        <h2 id="history-title">本要素修订历史</h2>
        <p class="history__sub">
          提交后先进入{{ cloudMode ? '云端' : '本机' }}待复核队列，状态与记录在此汇总；不写回原始数据。
        </p>
      </div>
      <button class="btn btn--small" type="button" :disabled="loading" @click="$emit('refresh')">
        {{ loading ? '读取中…' : '刷新' }}
      </button>
    </header>

    <p v-if="loading && !proposals.length" class="history__state">正在读取提案历史…</p>

    <div v-else-if="error" class="history__state history__state--error" role="alert">
      <span>{{ error }}</span>
      <button class="btn btn--small" type="button" @click="$emit('refresh')">重试</button>
    </div>

    <p v-else-if="!proposals.length" class="history__state history__state--empty">
      该要素尚无修订提案。提交后会在此显示状态与历史记录。
    </p>

    <ol v-else class="history__list">
      <li v-for="proposal in proposals" :key="proposal.id" class="history-item">
        <div class="history-item__top">
          <span class="history-item__id">{{ proposalId(proposal) }}</span>
          <span class="history-item__field">{{ fieldLabel(proposal.field) }}</span>
          <span class="status-badge" :class="`status-badge--${statusTone(proposal.status)}`">
            {{ statusLabel(proposal.status) }}
          </span>
          <time class="history-item__time">{{ formatTime(proposal.createdAt) }}</time>
        </div>

        <div class="history-item__values" :class="{ 'is-geometry': isGeometryField(proposal.field) }">
          <div class="value-block">
            <span class="value-block__label">旧值</span>
            <span class="value-block__text">{{ displayValue(proposal.field, proposal.oldValue) }}</span>
          </div>
          <div class="value-block value-block--new">
            <span class="value-block__label">新值</span>
            <span class="value-block__text">{{ displayValue(proposal.field, proposal.newValue) }}</span>
          </div>
        </div>

        <dl class="history-item__meta">
          <div>
            <dt>理由</dt>
            <dd>{{ proposalReason(proposal) }}</dd>
          </div>
          <div>
            <dt>来源</dt>
            <dd>{{ proposalSource(proposal) }}</dd>
          </div>
        </dl>
      </li>
    </ol>
  </section>
</template>

<style scoped>
.history {
  padding: 18px 20px 20px;
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  background: rgba(255, 255, 255, 0.76);
  box-shadow: 0 1px 2px rgba(20, 47, 64, 0.03), 0 14px 34px rgba(20, 47, 64, 0.05);
}

.panel__kicker {
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.12em;
  color: var(--teal-deep);
  margin-bottom: 3px;
}

.btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  padding: 8px 14px;
  border: 1px solid var(--line-strong);
  border-radius: var(--radius-control);
  background: #fffefb;
  color: var(--ink);
  font-family: var(--font-sans);
  font-size: 13px;
  font-weight: 600;
  line-height: 1.4;
  cursor: pointer;
  text-decoration: none;
  transition: background-color 0.15s ease, border-color 0.15s ease, color 0.15s ease;
}

.btn:hover:not(:disabled) {
  border-color: #b6ab93;
  background: #ffffff;
  color: var(--ink);
}

.btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.btn--small {
  padding: 5px 10px;
  font-size: 12px;
  border-radius: var(--radius-control);
}

.history__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
  margin-bottom: 18px;
}

.history__sub {
  margin-top: 6px;
  font-size: 13px;
  color: var(--ink-muted);
  line-height: 1.6;
}

.history__state {
  margin: 0;
  padding: 20px 18px;
  border: 1px dashed var(--line-strong);
  border-radius: var(--radius-card);
  background: #fcfbf7;
  color: var(--ink-soft);
  font-size: 14px;
  line-height: 1.7;
}

.history__state--empty {
  text-align: center;
}

.history__state--error {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  border-color: rgba(178, 74, 60, 0.35);
  background: #fdf4f1;
  color: #8a3327;
}

.history__list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.history-item {
  padding: 14px 16px;
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  background: #fcfbf8;
}

.history-item__top {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 10px;
}

.history-item__id {
  font-family: var(--font-mono);
  font-size: 12px;
  font-weight: 600;
  color: var(--ink);
}

.history-item__field {
  padding: 1px 8px;
  border-radius: var(--radius-pill);
  background: rgba(20, 47, 64, 0.07);
  color: var(--ink-soft);
  font-size: 12px;
}

.history-item__time {
  margin-left: auto;
  font-family: var(--font-mono);
  font-size: 11.5px;
  color: var(--ink-muted);
}

.status-badge {
  display: inline-flex;
  align-items: center;
  padding: 1px 8px;
  border-radius: var(--radius-pill);
  font-size: 12px;
  font-weight: 600;
  line-height: 1.7;
  border: 1px solid transparent;
}

.status-badge--pending {
  background: rgba(191, 132, 32, 0.12);
  color: #8a5a08;
  border-color: rgba(191, 132, 32, 0.26);
}

.status-badge--accepted,
.status-badge--approved {
  background: rgba(8, 127, 120, 0.12);
  color: var(--teal-deep);
  border-color: rgba(8, 127, 120, 0.24);
}

.status-badge--rejected {
  background: rgba(178, 74, 60, 0.1);
  color: #8a3327;
  border-color: rgba(178, 74, 60, 0.24);
}

.status-badge--info {
  background: rgba(43, 94, 138, 0.1);
  color: #25577f;
  border-color: rgba(43, 94, 138, 0.24);
}

.status-badge--neutral {
  background: rgba(20, 47, 64, 0.07);
  color: var(--ink-soft);
  border-color: rgba(20, 47, 64, 0.14);
}

.history-item__values {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 10px;
  margin-bottom: 10px;
}

.history-item__values.is-geometry {
  grid-template-columns: 1fr;
}

.value-block {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
  padding: 8px 10px;
  border-radius: var(--radius-card);
  background: rgba(20, 47, 64, 0.035);
}

.value-block--new {
  background: rgba(8, 127, 120, 0.065);
}

.value-block__label {
  font-size: 11px;
  letter-spacing: 0.06em;
  color: var(--ink-muted);
  font-weight: 600;
}

.value-block__text {
  font-size: 13.5px;
  line-height: 1.6;
  color: var(--ink);
  overflow-wrap: anywhere;
  white-space: pre-wrap;
}

.value-block--new .value-block__text {
  color: var(--teal-deep);
  font-weight: 500;
}

.history-item__meta {
  display: grid;
  grid-template-columns: minmax(0, 1.4fr) minmax(0, 1fr);
  gap: 10px 18px;
  margin: 0;
  font-size: 13px;
  line-height: 1.65;
}

.history-item__meta div {
  min-width: 0;
}

.history-item__meta dt {
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.06em;
  color: var(--ink-muted);
  margin-bottom: 1px;
}

.history-item__meta dd {
  margin: 0;
  color: var(--ink-soft);
  overflow-wrap: anywhere;
  white-space: pre-wrap;
}

@media (max-width: 640px) {
  .history__head {
    flex-direction: column;
    align-items: stretch;
  }

  .history-item__values,
  .history-item__meta {
    grid-template-columns: 1fr;
  }

  .history-item__time {
    margin-left: 0;
    width: 100%;
  }
}
</style>
