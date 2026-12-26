<script setup>
/*
 * UiLoading —— 轻量“正在加载”状态（供 async 视图的 loadingComponent 使用）
 * 用法：
 *   <UiLoading text="正在加载页面…" />
 *
 * 与 UiState(loading) 的差别：UiLoading 只做最小占用（一行 + 可选骨架），
 * 用于 defineAsyncComponent 的 loadingComponent 替换 App.vue 里的手写 h()。
 */
defineProps({
  text: { type: String, default: '正在加载…' },
  padding: { type: String, default: 'lg', validator: (v) => ['none', 'sm', 'md', 'lg'].includes(v) }
})
</script>

<template>
  <div class="ui-loading" :class="`ui-loading--${padding}`" role="status" aria-live="polite">
    <span class="ui-loading__spinner" aria-hidden="true" />
    <span class="ui-loading__text">{{ text }}</span>
  </div>
</template>

<style scoped>
.ui-loading {
  display: inline-flex;
  align-items: center;
  gap: 10px;
  color: var(--color-text-muted);
  font-size: var(--text-sm);
  letter-spacing: 0.04em;
}

.ui-loading--none {
  padding-block: 0;
}

.ui-loading--sm {
  padding-block: var(--space-4);
}

.ui-loading--md {
  padding-block: var(--space-12);
}

.ui-loading--lg {
  padding-block: var(--space-24);
}

.ui-loading__spinner {
  width: 14px;
  height: 14px;
  flex: none;
  border: 2px solid currentColor;
  border-right-color: transparent;
  border-radius: 50%;
  animation: ui-loading-spin 0.8s linear infinite;
}

@keyframes ui-loading-spin {
  to {
    transform: rotate(360deg);
  }
}

@media (prefers-reduced-motion: reduce) {
  .ui-loading__spinner {
    animation: none;
    border-right-color: currentColor;
    opacity: 0.55;
  }
}
</style>
