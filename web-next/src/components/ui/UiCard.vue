<script setup>
/*
 * UiCard —— 内容卡片（非交互容器）
 * 用法：
 *   <UiCard>
 *     <template #heading>标题</template>
 *     <template #actions><UiButton>详情</UiButton></template>
 *     正文…
 *   </UiCard>
 *
 * heading 自动成为 aria-labelledby 的目标，卡片在读屏中表现为可用标题定位的分组。
 * 需要可点击整卡时请用 UiPanel 或让卡片内含唯一主链接（不要整卡套点击处理）。
 */
import { useId } from 'vue'

defineProps({
  tone: { type: String, default: 'raised', validator: (v) => ['raised', 'sunken', 'plain'].includes(v) },
  padded: { type: Boolean, default: true },
  interactiveOnHover: { type: Boolean, default: false }
})

const headingId = `ui-card-${useId()}`
</script>

<template>
  <section
    class="ui-card"
    :class="[`ui-card--${tone}`, { 'ui-card--padded': padded, 'ui-card--hover': interactiveOnHover }]"
    :aria-labelledby="$slots.heading ? headingId : undefined"
  >
    <header v-if="$slots.heading || $slots.actions" class="ui-card__header">
      <div v-if="$slots.heading" :id="headingId" class="ui-card__heading">
        <slot name="heading" />
      </div>
      <div v-if="$slots.actions" class="ui-card__actions">
        <slot name="actions" />
      </div>
    </header>
    <div class="ui-card__body">
      <slot />
    </div>
    <footer v-if="$slots.footer" class="ui-card__footer">
      <slot name="footer" />
    </footer>
  </section>
</template>

<style scoped>
.ui-card {
  container-type: inline-size;
  display: flex;
  flex-direction: column;
  min-width: 0;
  border: var(--border-width) solid var(--color-border-strong);
  border-radius: var(--radius-card);
  background: var(--color-surface-raised);
  box-shadow: var(--shadow-soft);
  overflow: clip;
}

.ui-card--sunken {
  background: var(--color-surface-sunken);
  box-shadow: none;
}

.ui-card--plain {
  border-color: var(--color-border);
  box-shadow: none;
}

.ui-card--padded .ui-card__body {
  padding: var(--space-5) var(--space-6);
}

.ui-card__header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--space-3);
  padding: var(--space-4) var(--space-6);
  border-bottom: var(--border-width) solid var(--color-border);
}

.ui-card__heading {
  min-width: 0;
  font-family: var(--font-serif);
  font-size: var(--text-lg);
  font-weight: var(--font-weight-semibold);
  line-height: var(--leading-tight);
  color: var(--color-text);
  text-wrap: balance;
}

.ui-card__actions {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-2);
  flex: none;
}

.ui-card__footer {
  padding: var(--space-4) var(--space-6);
  border-top: var(--border-width) solid var(--color-border);
  background: var(--color-surface-sunken);
}

.ui-card--hover {
  transition: box-shadow var(--duration-base) var(--ease-standard);
}

.ui-card--hover:hover {
  box-shadow: var(--shadow-raised);
}

/* 容器查询：卡片放进窄容器（如侧栏）后自动改为纵向页头 */
@container (max-width: 340px) {
  .ui-card__header {
    flex-direction: column;
    align-items: stretch;
  }

  .ui-card__actions {
    justify-content: flex-start;
  }
}

@media (forced-colors: active) {
  .ui-card {
    border-color: CanvasText;
  }
}
</style>
