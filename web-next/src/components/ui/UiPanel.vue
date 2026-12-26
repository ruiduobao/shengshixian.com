<script setup>
/*
 * UiPanel —— 页面区块容器（扁平描边，无卡片阴影）
 * 与 UiCard 的差别：UiPanel 用于“工具面板/侧栏区块/表单区”，偏布局语义；
 * UiCard 用于可独立阅读的“内容项”。两者都输出 section + aria-labelledby。
 *
 * 用法：
 *   <UiPanel title="筛选条件" :heading-level="3" :collapsible="true">
 *     <template #actions><UiButton size="sm">重置</UiButton></template>
 *     表单……
 *   </UiPanel>
 *
 * 说明：collapsible 用原生 details/summary（默认展开），不手写折叠状态机。
 */
import { computed, useId } from 'vue'

const props = defineProps({
  title: { type: String, default: '' },
  headingLevel: { type: Number, default: 3 },
  collapsible: { type: Boolean, default: false },
  defaultOpen: { type: Boolean, default: true },
  tone: { type: String, default: 'plain', validator: (v) => ['plain', 'raised', 'sunken'].includes(v) },
  padded: { type: Boolean, default: true },
  sticky: { type: Boolean, default: false }
})

const headingTag = computed(() => `h${Math.min(Math.max(props.headingLevel, 1), 6)}`)
const headingId = `ui-panel-${useId()}`
</script>

<template>
  <details
    v-if="collapsible"
    class="ui-panel ui-panel--collapsible"
    :class="[`ui-panel--${tone}`, { 'ui-panel--padded': padded }]"
    :open="defaultOpen"
  >
    <summary class="ui-panel__summary">
      <component :is="headingTag" :id="headingId" class="ui-panel__title">{{ title }}</component>
      <span class="ui-panel__chevron" aria-hidden="true" />
      <div v-if="$slots.actions" class="ui-panel__summary-actions" @click.stop>
        <slot name="actions" />
      </div>
    </summary>
    <div class="ui-panel__body">
      <slot />
    </div>
  </details>

  <section
    v-else
    class="ui-panel"
    :class="[`ui-panel--${tone}`, { 'ui-panel--padded': padded, 'ui-panel--sticky': sticky }]"
    :aria-labelledby="title ? headingId : undefined"
  >
    <header v-if="title || $slots.actions" class="ui-panel__header">
      <component :is="headingTag" v-if="title" :id="headingId" class="ui-panel__title">
        {{ title }}
      </component>
      <div v-if="$slots.actions" class="ui-panel__actions">
        <slot name="actions" />
      </div>
    </header>
    <div class="ui-panel__body">
      <slot />
    </div>
    <footer v-if="$slots.footer" class="ui-panel__footer">
      <slot name="footer" />
    </footer>
  </section>
</template>

<style scoped>
.ui-panel {
  container-type: inline-size;
  min-width: 0;
  border: var(--border-width) solid var(--color-border-strong);
  background: var(--color-surface-raised);
}

.ui-panel--raised {
  border-radius: var(--radius-card);
  box-shadow: var(--shadow-soft);
}

.ui-panel--sunken {
  background: var(--color-surface-sunken);
}

.ui-panel--padded .ui-panel__body,
.ui-panel--padded .ui-panel__footer {
  padding: var(--space-4) var(--space-5);
}

.ui-panel--sticky {
  position: sticky;
  top: calc(var(--header-h) + var(--space-3));
}

.ui-panel__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-3);
  padding: var(--space-3) var(--space-5);
  border-bottom: var(--border-width) solid var(--color-border);
}

.ui-panel__title {
  min-width: 0;
  margin: 0;
  font-family: var(--font-sans);
  font-size: var(--text-sm);
  font-weight: var(--font-weight-semibold);
  letter-spacing: var(--tracking-wide);
  color: var(--color-text-secondary);
  text-wrap: balance;
}

.ui-panel__actions {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-2);
  flex: none;
}

.ui-panel__footer {
  border-top: var(--border-width) solid var(--color-border);
  background: var(--color-surface-sunken);
}

/* 折叠：原生 summary 自带键盘与 aria-expanded，无需脚本 */
.ui-panel--collapsible {
  border-radius: var(--radius-md);
  overflow: clip;
}

.ui-panel__summary {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  min-height: var(--target-touch);
  padding: var(--space-2) var(--space-5);
  cursor: pointer;
  list-style: none;
  background: var(--color-surface-sunken);
}

.ui-panel__summary::-webkit-details-marker {
  display: none;
}

.ui-panel__summary:focus-visible {
  outline: var(--focus-ring-width) solid var(--color-focus-ring);
  outline-offset: calc(var(--focus-ring-offset) * -1);
}

.ui-panel__summary .ui-panel__title {
  flex: 1 1 auto;
}

.ui-panel__summary-actions {
  flex: none;
  display: flex;
  gap: var(--space-2);
}

.ui-panel__chevron {
  width: 8px;
  height: 8px;
  flex: none;
  border-right: 1.5px solid currentColor;
  border-bottom: 1.5px solid currentColor;
  /* 独立 rotate 属性：不与 transform 争抢同一属性，便于以后叠加动画 */
  rotate: 45deg;
  transition: rotate var(--duration-base) var(--ease-standard);
}

.ui-panel--collapsible[open] .ui-panel__chevron {
  rotate: -135deg;
}

.ui-panel--collapsible .ui-panel__body {
  border-top: var(--border-width) solid var(--color-border);
}

@container (max-width: 320px) {
  .ui-panel__header {
    flex-direction: column;
    align-items: flex-start;
  }
}

@media (prefers-reduced-motion: reduce) {
  .ui-panel__chevron {
    transition: none;
  }
}

@media (forced-colors: active) {
  .ui-panel {
    border-color: CanvasText;
  }

  .ui-panel__chevron {
    border-color: CanvasText;
  }
}
</style>
