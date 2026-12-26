<script setup>
/*
 * 单值展示：把提案的 baseline / newValue 呈现为“数据类型 + 摘要 + 完整 JSON”。
 *
 * 安全：
 * - 只做纯文本插值和有上限的 JSON 序列化；不使用 v-html；不把值当链接。
 * - 几何值只输出统计摘要（类型、部件数、顶点数、外包框），并提供原文查看（截断）。
 * - 结构化对象用有界 JSON 文本展示，避免巨型坐标数组撑爆页面。
 */
import { computed, ref } from 'vue'
import { parseGeometryValue, summarizeShape, formatBBox } from './geometry.js'
import { stringifyBounded } from './format.js'
import { clipPlain, formatCount } from './moderationFormat.js'

const props = defineProps({
  /** 归一化后的值：{ kind, text, value? } */
  value: { type: Object, default: () => ({ kind: 'missing', text: '' }) },
  label: { type: String, required: true },
  tone: { type: String, default: 'old', validator: (v) => ['old', 'new'].includes(v) },
  /** 纯文本差异分段（由 moderationFormat.buildTextDiff 生成），可选 */
  diffSegments: { type: Array, default: null }
})

const expanded = ref(false)
const PREVIEW_CHARS = 1200

const kind = computed(() => (props.value && props.value.kind) || 'missing')

const JSON_MAX = 2400
const jsonView = computed(() => {
  const v = props.value
  if (!v || kind.value !== 'object') return null
  const bounded = stringifyBounded(v.value, JSON_MAX)
  return bounded
})

const geometry = computed(() => {
  const v = props.value
  if (!v) return null
  const raw = kind.value === 'object' ? v.value : (kind.value === 'text' ? v.text : null)
  if (!raw) return null
  const shape = parseGeometryValue(raw)
  if (!shape) return null
  const stats = summarizeShape(shape)
  return stats
})

const rawText = computed(() => {
  const v = props.value
  if (!v) return ''
  if (kind.value === 'text' || kind.value === 'scalar') return v.text || ''
  return ''
})

const previewText = computed(() => {
  const raw = rawText.value
  if (!raw) return ''
  return clipPlain(raw, PREVIEW_CHARS)
})

const isLong = computed(() => rawText.value.length > PREVIEW_CHARS)

const isEmpty = computed(() => kind.value === 'null' || kind.value === 'empty' || kind.value === 'missing')

const emptyText = computed(() => {
  if (props.tone === 'old') {
    if (kind.value === 'missing') return '无基线，原值未核实'
    if (kind.value === 'null') return '原字段为空'
  }
  if (kind.value === 'missing') return '接口未返回该字段'
  if (kind.value === 'null') return '空（null）'
  return '空字符串'
})

const kindLabel = computed(() => {
  if (geometry.value) return '几何'
  switch (kind.value) {
    case 'text': return '文本'
    case 'scalar': return '数值/布尔'
    case 'object': return '结构化对象'
    case 'null': return '空值'
    case 'empty': return '空文本'
    default: return '未提供'
  }
})

const ariaLabel = computed(() => `${props.label}（${kindLabel.value}）`)
</script>

<template>
  <section class="mval" :class="`mval--${tone}`" :aria-label="ariaLabel">
    <header class="mval__head">
      <span class="mval__label">{{ label }}</span>
      <span class="mval__kind">{{ kindLabel }}</span>
    </header>

    <p v-if="isEmpty" class="mval__empty">{{ emptyText }}</p>

    <template v-else-if="geometry">
      <ul class="mval__stats">
        <li>{{ geometry.kindLabel }}<span v-if="geometry.typeLabel"> · {{ geometry.typeLabel }}</span></li>
        <li>{{ clipPlain(geometry.partsText, 80) || '部件统计缺失' }}</li>
        <li>顶点 {{ formatCount(geometry.vertexCount) }}</li>
        <li>外包框 {{ formatBBox(geometry.bbox) }}</li>
      </ul>
      <p class="mval__note">几何只显示统计摘要，完整坐标图形见下方“几何对照”。</p>
    </template>

    <template v-else-if="kind === 'object'">
      <pre class="mval__json">{{ jsonView?.text || '{}' }}</pre>
      <p v-if="jsonView?.truncated" class="mval__note">对象较大，已截断显示。</p>
    </template>

    <template v-else-if="diffSegments">
      <p class="mval__diff">
        <span
          v-for="(seg, i) in diffSegments"
          :key="i"
          :class="seg.changed ? 'is-changed' : 'is-same'"
        >{{ seg.text }}</span>
      </p>
    </template>

    <template v-else>
      <p class="mval__text">{{ previewText || '（无内容）' }}</p>
    </template>

    <div v-if="!isEmpty && !geometry && kind !== 'object' && isLong" class="mval__foot">
      <button
        type="button"
        class="mval__toggle"
        :aria-expanded="expanded ? 'true' : 'false'"
        @click="expanded = !expanded"
      >{{ expanded ? '收起全文' : '展开全文' }}</button>
      <span class="mval__note">共 {{ formatCount(rawText.length) }} 字符</span>
    </div>

    <pre
      v-if="expanded && !isEmpty && !geometry && kind !== 'object' && rawText"
      class="mval__raw"
    >{{ rawText }}</pre>

    <p v-if="geometry" class="mval__note">几何完整坐标仅在几何对照区域按统计展示，不在此展开原始坐标。</p>
  </section>
</template>

<style scoped>
.mval {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  min-width: 0;
  padding: var(--space-3);
  border: var(--border-width) solid var(--color-border);
  border-left: 3px solid var(--color-border-strong);
  border-radius: var(--radius-sm);
  background: var(--color-surface-raised);
}

.mval--old {
  border-left-color: var(--state-danger-line);
}

.mval--new {
  border-left-color: var(--color-accent);
}

.mval__head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--space-2);
  min-width: 0;
}

.mval__label {
  font-size: var(--text-xs);
  font-weight: var(--font-weight-semibold);
  letter-spacing: var(--tracking-wide);
  color: var(--color-text-secondary);
}

.mval__kind {
  flex: none;
  font-size: var(--text-2xs);
  color: var(--color-text-muted);
  border: var(--border-width) solid var(--color-border-strong);
  border-radius: var(--radius-pill);
  padding: 1px 8px;
}

.mval__empty {
  margin: 0;
  font-size: var(--text-sm);
  color: var(--color-text-muted);
  font-style: italic;
}

.mval__stats {
  margin: 0;
  padding-left: 1.1em;
  font-size: var(--text-sm);
  line-height: var(--leading-snug);
  color: var(--color-text);
}

.mval__text {
  margin: 0;
  font-size: var(--text-base);
  line-height: var(--leading-snug);
  color: var(--color-text);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.mval__diff {
  margin: 0;
  font-size: var(--text-base);
  line-height: var(--leading-snug);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  color: var(--color-text);
}

.mval__diff .is-changed {
  background: var(--color-accent-wash-strong);
  border-radius: 2px;
  box-shadow: 0 0 0 1px var(--color-accent-wash-strong);
}

.mval--old .mval__diff .is-changed {
  background: var(--color-danger-wash);
  box-shadow: 0 0 0 1px var(--color-danger-wash);
}

.mval__json,
.mval__raw {
  margin: 0;
  max-height: 320px;
  overflow: auto;
  padding: var(--space-2);
  border: var(--border-width) solid var(--color-border);
  border-radius: var(--radius-xs);
  background: var(--color-surface-sunken);
  color: var(--color-text-secondary);
  font-family: var(--font-mono);
  font-size: var(--text-xs);
  line-height: var(--leading-snug);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.mval__foot {
  display: flex;
  align-items: center;
  gap: var(--space-3);
}

.mval__toggle {
  appearance: none;
  min-height: var(--target-min);
  padding: 0;
  border: 0;
  background: none;
  color: var(--color-accent-strong);
  font-family: inherit;
  font-size: var(--text-xs);
  font-weight: var(--font-weight-semibold);
  text-decoration: underline;
  text-underline-offset: 0.18em;
  cursor: pointer;
}

.mval__toggle:focus-visible {
  outline: var(--focus-ring-width) solid var(--color-focus-ring);
  outline-offset: var(--focus-ring-offset);
}

.mval__note {
  margin: 0;
  font-size: var(--text-2xs);
  color: var(--color-text-muted);
  line-height: var(--leading-snug);
}

@media (forced-colors: active) {
  .mval__diff .is-changed {
    outline: 2px solid Highlight;
  }
}
</style>
