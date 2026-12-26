<script setup>
/*
 * UiTabs —— 标签页（WAI-ARIA Tabs 模式，手动激活 + 方向键漫游）
 * 用法：
 *   <UiTabs v-model="tab" :items="[{ id:'map', label:'地图' }, { id:'list', label:'名录' }]">
 *     <template #map>地图内容</template>
 *     <template #list>名录内容</template>
 *   </UiTabs>
 *
 * 也可用 slots 自动收集：<UiTabs v-model="tab" label="内容视图"><template #a>…</template></UiTabs>
 * —— items 省略时从插槽名推断（不含 actions 等保留名）。
 *
 * 无障碍要点：
 * - tablist + tab + tabpanel 语义，aria-controls / aria-labelledby 双向关联；
 * - 手动激活（不自动切换焦点内容）、roving tabindex（只有选中项 tabindex=0）；
 * - Home/End + 左右/上下方向键切换（横向用左右，纵向用上下）；
 * - 选中态由 aria-selected 与视觉双重表达，不只靠颜色。
 */
import { computed, nextTick, ref, useId, useSlots } from 'vue'

const props = defineProps({
  modelValue: { type: [String, Number], default: '' },
  items: { type: Array, default: () => [] },
  label: { type: String, default: '内容视图' },
  orientation: { type: String, default: 'horizontal', validator: (v) => ['horizontal', 'vertical'].includes(v) }
})

const emit = defineEmits(['update:modelValue', 'change'])

const uid = useId()
const baseId = `ui-tabs-${uid}`
const slots = useSlots()
const tabRefs = ref([])

const resolvedItems = computed(() => {
  const source = props.items?.length
    ? props.items
    : Object.keys(slots || {})
        .filter((name) => !['default', 'actions'].includes(name))
        .map((name) => ({ id: name, label: name }))
  return source.map((item) => ({
    id: String(item.id ?? item.value),
    label: item.label ?? item.text ?? String(item.id ?? item.value),
    disabled: Boolean(item.disabled)
  }))
})

const activeId = computed(() => {
  const current = String(props.modelValue ?? '')
  const exists = resolvedItems.value.some((item) => item.id === current)
  return exists ? current : resolvedItems.value[0]?.id || ''
})

const activeIndex = computed(() => resolvedItems.value.findIndex((item) => item.id === activeId.value))

function tabId(id) {
  return `${baseId}-tab-${id}`
}

function panelId(id) {
  return `${baseId}-panel-${id}`
}

function select(item) {
  if (item.disabled || item.id === activeId.value) return
  emit('update:modelValue', item.id)
  emit('change', item.id)
}

function onKeydown(event) {
  const list = resolvedItems.value
  if (!list.length) return
  const nextKeys = props.orientation === 'vertical' ? ['ArrowDown', 'ArrowUp'] : ['ArrowRight', 'ArrowLeft']
  const prevKey = nextKeys[1]
  const nextKey = nextKeys[0]
  const current = activeIndex.value
  let target = current

  if (event.key === nextKey) {
    target = (current + 1) % list.length
  } else if (event.key === prevKey) {
    target = (current - 1 + list.length) % list.length
  } else if (event.key === 'Home') {
    target = 0
  } else if (event.key === 'End') {
    target = list.length - 1
  } else {
    return
  }

  event.preventDefault()
  // 跳过 disabled 项：最多绕一圈
  let attempts = 0
  while (list[target]?.disabled && attempts < list.length) {
    target = event.key === prevKey ? (target - 1 + list.length) % list.length : (target + 1) % list.length
    attempts += 1
  }
  const item = list[target]
  if (item && !item.disabled) {
    select(item)
    nextTick(() => tabRefs.value[target]?.focus())
  }
}
</script>

<template>
  <div class="ui-tabs" :class="`ui-tabs--${orientation}`">
    <div
      class="ui-tabs__list"
      role="tablist"
      :aria-label="label"
      :aria-orientation="orientation"
      @keydown="onKeydown"
    >
      <button
        v-for="(item, index) in resolvedItems"
        :id="tabId(item.id)"
        :key="item.id"
        ref="tabRefs"
        class="ui-tabs__tab"
        type="button"
        role="tab"
        :aria-selected="item.id === activeId ? 'true' : 'false'"
        :aria-controls="panelId(item.id)"
        :tabindex="item.id === activeId ? 0 : -1"
        :disabled="item.disabled"
        @click="select(item)"
      >{{ item.label }}</button>
    </div>

    <div
      v-for="item in resolvedItems"
      v-show="item.id === activeId"
      :id="panelId(item.id)"
      :key="`panel-${item.id}`"
      class="ui-tabs__panel"
      role="tabpanel"
      :aria-labelledby="tabId(item.id)"
      tabindex="0"
    >
      <slot :name="item.id" />
    </div>
  </div>
</template>

<style scoped>
.ui-tabs {
  min-width: 0;
}

.ui-tabs__list {
  display: flex;
  gap: 2px;
  padding-bottom: 1px;
  border-bottom: var(--border-width) solid var(--color-border);
  overflow-x: auto;
  scrollbar-width: thin;
}

.ui-tabs--vertical .ui-tabs__list {
  flex-direction: column;
  padding-bottom: 0;
  padding-right: 1px;
  border-bottom: 0;
  border-right: var(--border-width) solid var(--color-border);
  overflow-x: visible;
}

.ui-tabs__tab {
  appearance: none;
  flex: none;
  min-height: var(--target-min);
  padding: 8px 14px;
  border: 0;
  border-bottom: 2px solid transparent;
  background: transparent;
  color: var(--color-text-secondary);
  font-family: var(--font-sans);
  font-size: var(--text-sm);
  font-weight: var(--font-weight-semibold);
  white-space: nowrap;
  cursor: pointer;
  transition: color var(--duration-base) var(--ease-standard),
    border-color var(--duration-base) var(--ease-standard),
    background-color var(--duration-base) var(--ease-standard);
}

.ui-tabs__tab:hover:not(:disabled) {
  color: var(--color-text);
  background: var(--color-ink-wash);
}

.ui-tabs__tab[aria-selected="true"] {
  border-bottom-color: var(--color-accent);
  color: var(--color-accent-strong);
}

.ui-tabs--vertical .ui-tabs__tab {
  border-bottom: 0;
  border-right: 2px solid transparent;
  text-align: start;
}

.ui-tabs--vertical .ui-tabs__tab[aria-selected="true"] {
  border-right-color: var(--color-accent);
}

.ui-tabs__tab:disabled {
  color: var(--color-text-muted);
  cursor: not-allowed;
}

.ui-tabs__tab:focus-visible {
  outline: var(--focus-ring-width) solid var(--color-focus-ring);
  outline-offset: calc(var(--focus-ring-offset) * -1);
}

.ui-tabs__panel {
  padding-top: var(--space-4);
  min-width: 0;
}

.ui-tabs__panel:focus-visible {
  outline: var(--focus-ring-width) solid var(--color-focus-ring);
  outline-offset: var(--focus-ring-offset);
}

@media (forced-colors: active) {
  .ui-tabs__tab[aria-selected="true"] {
    border-bottom-color: Highlight;
    color: CanvasText;
  }

  .ui-tabs--vertical .ui-tabs__tab[aria-selected="true"] {
    border-right-color: Highlight;
    border-bottom-color: transparent;
  }
}
</style>
