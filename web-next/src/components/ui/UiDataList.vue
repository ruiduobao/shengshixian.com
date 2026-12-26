<script setup>
/*
 * UiDataList —— 键值对清单（语义 <dl>）
 * 用法：
 *   <UiDataList :items="[{ label:'年份', value:'2026' }, { label:'省级', value:'34' }]" />
 *   <UiDataList :items="facts" layout="columns" :columns="2">
 *     <template #value-name="{ item }"><strong>{{ item.value }}</strong></template>
 *   </UiDataList>
 *
 * 为什么用 dl：
 * - “名称—数值”是定义/描述关系，dl 在读屏里会成对朗读（dt 与 dd 关联），
 *   比 div + span 更准确；也便于样式上做成两列/三列网格。
 * - items 省略时也可用 slot：<template #item-label>…</template> 不推荐，优先 items。
 */
import { computed } from 'vue'

const props = defineProps({
  items: { type: Array, default: () => [] },
  layout: { type: String, default: 'rows', validator: (v) => ['rows', 'columns', 'inline'].includes(v) },
  columns: { type: Number, default: 2 },
  compact: { type: Boolean, default: false },
  labelWidth: { type: String, default: 'auto' }
})

const normalized = computed(() =>
  props.items.map((item, index) => ({
    key: item.key ?? item.label ?? String(index),
    label: item.label ?? item.name ?? '',
    value: item.value,
    hint: item.hint ?? '',
    tone: item.tone ?? ''
  }))
)
</script>

<template>
  <dl
    class="ui-datalist"
    :class="[`ui-datalist--${layout}`, { 'ui-datalist--compact': compact }]"
    :style="layout === 'rows' && labelWidth !== 'auto' ? { '--ui-dl-label': labelWidth } : undefined"
  >
    <div
      v-for="(item, index) in normalized"
      :key="item.key"
      class="ui-datalist__pair"
      :style="layout === 'columns' ? { '--ui-dl-cols': String(columns) } : undefined"
    >
      <dt class="ui-datalist__label">
        <slot name="label" :item="item" :index="index">{{ item.label }}</slot>
      </dt>
      <dd class="ui-datalist__value" :class="item.tone ? `ui-datalist__value--${item.tone}` : undefined">
        <slot name="value" :item="item" :index="index">{{ item.value }}</slot>
        <span v-if="item.hint" class="ui-datalist__hint">{{ item.hint }}</span>
      </dd>
    </div>
  </dl>
</template>

<style scoped>
.ui-datalist {
  margin: 0;
  min-width: 0;
}

.ui-datalist__pair {
  min-width: 0;
}

.ui-datalist--rows .ui-datalist__pair {
  display: grid;
  grid-template-columns: minmax(0, var(--ui-dl-label, max-content)) minmax(0, 1fr);
  align-items: baseline;
  gap: var(--space-2) var(--space-4);
  padding: 6px 0;
  border-bottom: 1px dashed var(--color-border);
}

.ui-datalist--rows .ui-datalist__pair:last-child {
  border-bottom: 0;
}

.ui-datalist--compact .ui-datalist__pair {
  padding: 3px 0;
}

.ui-datalist--columns {
  display: grid;
  grid-template-columns: repeat(var(--ui-dl-cols, 2), minmax(0, 1fr));
  gap: var(--space-3) var(--space-5);
}

.ui-datalist--columns .ui-datalist__pair {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.ui-datalist--inline {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-2) var(--space-5);
}

.ui-datalist--inline .ui-datalist__pair {
  display: inline-flex;
  align-items: baseline;
  gap: 6px;
}

.ui-datalist__label {
  margin: 0;
  color: var(--color-text-muted);
  font-size: var(--text-xs);
  font-weight: var(--font-weight-semibold);
  letter-spacing: 0.02em;
}

.ui-datalist__value {
  margin: 0;
  min-width: 0;
  color: var(--color-text);
  font-size: var(--text-sm);
  font-variant-numeric: tabular-nums;
  overflow-wrap: anywhere;
}

.ui-datalist__value--accent {
  color: var(--color-accent-strong);
}

.ui-datalist__value--warning {
  color: var(--color-warning-text);
}

.ui-datalist__value--danger {
  color: var(--color-danger-text);
}

.ui-datalist__hint {
  display: block;
  margin-top: 2px;
  color: var(--color-text-muted);
  font-size: var(--text-2xs);
  font-weight: var(--font-weight-regular);
  letter-spacing: 0;
}

@container (max-width: 360px) {
  .ui-datalist--columns {
    grid-template-columns: minmax(0, 1fr);
  }
}

@media (forced-colors: active) {
  .ui-datalist__pair {
    border-color: GrayText;
  }
}
</style>
