<script setup>
/*
 * UiState —— 统一的加载 / 空 / 错误 / 完成状态块
 * 用法：
 *   <UiState state="loading" title="正在加载地图" />
 *   <UiState state="empty" title="该层暂无单位" description="换一个层级再试" />
 *   <UiState state="error" title="加载失败" :description="msg">
 *     <template #actions><UiButton @click="retry">重试</UiButton></template>
 *   </UiState>
 *
 * 无障碍：
 * - loading 用 role="status" + aria-live="polite"（不打断正在朗读的内容）。
 * - error 默认 role="alert"（出错必须立即播报），可通过 role 覆盖。
 * - 图标仅装饰（aria-hidden），信息全部由 title/description 文字承载。
 * - 不再手绘重试按钮：actions 由调用方注入 UiButton，避免出现 8 种按钮变体。
 */
defineProps({
  state: {
    type: String,
    default: 'empty',
    validator: (v) => ['loading', 'empty', 'error', 'success'].includes(v)
  },
  title: { type: String, default: '' },
  description: { type: String, default: '' },
  role: { type: String, default: undefined },
  compact: { type: Boolean, default: false },
  align: { type: String, default: 'center', validator: (v) => ['start', 'center'].includes(v) }
})
</script>

<template>
  <div
    class="ui-state"
    :class="[`ui-state--${state}`, { 'ui-state--compact': compact, 'ui-state--start': align === 'start' }]"
    :role="role || (state === 'error' ? 'alert' : 'status')"
    :aria-live="state === 'error' ? 'assertive' : 'polite'"
    :aria-busy="state === 'loading' ? 'true' : undefined"
  >
    <span class="ui-state__icon" aria-hidden="true">
      <template v-if="state === 'loading'">
        <span class="ui-state__spinner" />
      </template>
      <template v-else-if="state === 'error'">!</template>
      <template v-else-if="state === 'success'">✓</template>
    </span>
    <div class="ui-state__text">
      <p v-if="title" class="ui-state__title">{{ title }}</p>
      <p v-if="description" class="ui-state__description">{{ description }}</p>
      <slot />
    </div>
    <div v-if="$slots.actions" class="ui-state__actions">
      <slot name="actions" />
    </div>
  </div>
</template>

<style scoped>
.ui-state {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: var(--space-3);
  padding: var(--space-8) var(--space-6);
  border: 1px dashed var(--color-border-strong);
  border-radius: var(--radius-md);
  background: rgba(255, 255, 255, 0.42);
  color: var(--color-text-secondary);
  text-align: center;
}

.ui-state--start {
  align-items: flex-start;
  text-align: start;
}

.ui-state--compact {
  flex-direction: row;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--space-2) var(--space-3);
  padding: var(--space-3) var(--space-4);
  text-align: start;
}

.ui-state--error {
  border-style: solid;
  border-color: var(--color-danger-line);
  background: var(--color-danger-wash);
}

.ui-state--success {
  border-style: solid;
  border-color: var(--state-success-line);
  background: rgba(31, 107, 79, 0.05);
}

.ui-state__icon {
  display: inline-grid;
  place-items: center;
  width: 28px;
  height: 28px;
  flex: none;
  border: 1.5px solid currentColor;
  border-radius: 50%;
  font-size: var(--text-sm);
  font-weight: var(--font-weight-bold);
  color: var(--color-accent-strong);
}

.ui-state--error .ui-state__icon {
  color: var(--color-danger-text);
  border-color: var(--color-danger-text);
}

.ui-state--success .ui-state__icon {
  color: var(--state-success-text);
  border-color: var(--state-success-text);
}

.ui-state--compact .ui-state__icon {
  width: 20px;
  height: 20px;
}

.ui-state__spinner {
  width: 13px;
  height: 13px;
  border: 2px solid currentColor;
  border-right-color: transparent;
  border-radius: 50%;
  animation: ui-state-spin 0.8s linear infinite;
}

.ui-state__text {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}

.ui-state__title {
  margin: 0;
  color: var(--color-text);
  font-size: var(--text-base);
  font-weight: var(--font-weight-semibold);
  text-wrap: balance;
}

.ui-state--compact .ui-state__title {
  font-size: var(--text-sm);
}

.ui-state__description {
  margin: 0;
  font-size: var(--text-sm);
  line-height: var(--leading-snug);
  color: var(--color-text-muted);
  text-wrap: pretty;
}

.ui-state__actions {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-2);
  justify-content: center;
}

.ui-state--start .ui-state__actions,
.ui-state--compact .ui-state__actions {
  justify-content: flex-start;
}

@keyframes ui-state-spin {
  to {
    transform: rotate(360deg);
  }
}

@media (prefers-reduced-motion: reduce) {
  .ui-state__spinner {
    animation: none;
    border-right-color: currentColor;
    opacity: 0.55;
  }

  /* 减少动态时不显示“正在转动”，改用文字即可（title 已说明状态） */
}

@media (forced-colors: active) {
  .ui-state {
    border-color: CanvasText;
  }

  .ui-state__icon {
    border-color: CanvasText;
    color: CanvasText;
  }
}
</style>
