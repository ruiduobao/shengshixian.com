<script setup>
/*
 * UiSkeleton —— 加载骨架（装饰性，读屏无感）
 * 用法：
 *   <UiSkeleton :lines="3" />
 *   <UiSkeleton width="60%" height="1.25rem" radius="sm" />
 *   <UiSkeleton variant="map" />   // 大块方形占位，用在等待地图/表格时
 *
 * 无障碍：整体 aria-hidden，真正的加载状态交给 UiState/UiLoading 承担，
 * 避免读屏读到一堆“空白块”。
 */
defineProps({
  lines: { type: Number, default: 3 },
  width: { type: String, default: '100%' },
  height: { type: String, default: null },
  radius: { type: String, default: 'xs', validator: (v) => ['xs', 'sm', 'md', 'lg'].includes(v) },
  variant: { type: String, default: 'text', validator: (v) => ['text', 'map', 'card'].includes(v) },
  animated: { type: Boolean, default: true }
})
</script>

<template>
  <div
    class="ui-skeleton"
    :class="[`ui-skeleton--${variant}`, `ui-skeleton--radius-${radius}`, { 'is-animated': animated }]"
    :style="height ? { width, height } : { width }"
    aria-hidden="true"
  >
    <template v-if="variant === 'text'">
      <span
        v-for="line in Math.max(1, lines)"
        :key="line"
        class="ui-skeleton__line"
        :style="{ width: line === Math.max(1, lines) && lines > 1 ? '62%' : '100%' }"
      />
    </template>
    <span v-else class="ui-skeleton__block" />
  </div>
</template>

<style scoped>
.ui-skeleton {
  display: flex;
  flex-direction: column;
  gap: 9px;
  width: 100%;
  pointer-events: none;
}

.ui-skeleton--map {
  display: block;
  min-height: 260px;
  aspect-ratio: 4 / 3;
  border-radius: var(--radius-lg);
  background: var(--color-surface-sunken);
  overflow: hidden;
}

.ui-skeleton--card {
  display: block;
  min-height: 140px;
  border-radius: var(--radius-md);
  background: var(--color-surface-sunken);
  overflow: hidden;
}

.ui-skeleton__line,
.ui-skeleton__block {
  display: block;
  height: 0.85em;
  border-radius: var(--radius-xs);
  background: linear-gradient(
      90deg,
      rgba(20, 47, 64, 0.06) 25%,
      rgba(20, 47, 64, 0.11) 37%,
      rgba(20, 47, 64, 0.06) 63%
    )
    0 0 / 400% 100%;
}

.ui-skeleton--map .ui-skeleton__block,
.ui-skeleton--card .ui-skeleton__block {
  width: 100%;
  height: 100%;
  border-radius: inherit;
}

.ui-skeleton__line:last-child {
  height: 0.85em;
}

.ui-skeleton--radius-sm .ui-skeleton__line,
.ui-skeleton--radius-sm .ui-skeleton__block {
  border-radius: var(--radius-sm);
}

.ui-skeleton--radius-md .ui-skeleton__line,
.ui-skeleton--radius-md .ui-skeleton__block {
  border-radius: var(--radius-md);
}

.ui-skeleton--radius-lg .ui-skeleton__line,
.ui-skeleton--radius-lg .ui-skeleton__block {
  border-radius: var(--radius-lg);
}

.ui-skeleton.is-animated .ui-skeleton__line,
.ui-skeleton.is-animated .ui-skeleton__block {
  animation: ui-skeleton-shimmer 1.6s var(--ease-in-out) infinite;
}

@keyframes ui-skeleton-shimmer {
  from {
    background-position: 100% 0;
  }

  to {
    background-position: 0 0;
  }
}

/* 减少动态：换成静态底色（不再移动），依然能表达“此处占位” */
@media (prefers-reduced-motion: reduce) {
  .ui-skeleton.is-animated .ui-skeleton__line,
  .ui-skeleton.is-animated .ui-skeleton__block {
    animation: none;
    background: rgba(20, 47, 64, 0.07);
  }
}

@media (forced-colors: active) {
  .ui-skeleton__line,
  .ui-skeleton__block {
    background: Canvas;
    border: 1px solid GrayText;
  }
}
</style>
