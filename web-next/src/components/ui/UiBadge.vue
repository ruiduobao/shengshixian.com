<script setup>
/*
 * UiBadge —— 状态徽标 / 标签
 * 用法：
 *   <UiBadge tone="success">已核验</UiBadge>
 *   <UiBadge tone="warning" shape="tag">部分覆盖</UiBadge>
 *   <UiBadge :dot="true">原生精度</UiBadge>
 *
 * 设计要点：
 * - 不依赖颜色传达状态：warning/danger 等额外把语义写入 title 与 data-tone，
 *   并支持 dot + 文字组合；强烈建议徽标内始终带文字（不要只放色块）。
 * - 尺寸 22px 高是**非交互**元素，不受 24px 点击目标约束；若做成可点击请套 UiButton。
 */
defineProps({
  tone: {
    type: String,
    default: 'neutral',
    validator: (v) => ['neutral', 'accent', 'success', 'warning', 'danger', 'info'].includes(v)
  },
  shape: { type: String, default: 'badge', validator: (v) => ['badge', 'tag'].includes(v) },
  dot: { type: Boolean, default: false },
  size: { type: String, default: 'sm', validator: (v) => ['xs', 'sm', 'md'].includes(v) }
})
</script>

<template>
  <span
    class="ui-badge"
    :class="[`ui-badge--${tone}`, `ui-badge--${shape}`, `ui-badge--${size}`]"
    :data-tone="tone"
  >
    <span v-if="dot" class="ui-badge__dot" aria-hidden="true" />
    <slot />
  </span>
</template>

<style scoped>
.ui-badge {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  max-width: 100%;
  padding: 2px 8px;
  border: var(--border-width) solid var(--color-border-strong);
  border-radius: var(--radius-xs);
  background: var(--color-surface-sunken);
  color: var(--color-text-secondary);
  font-family: var(--font-sans);
  font-size: var(--text-xs);
  font-weight: var(--font-weight-semibold);
  line-height: 1.5;
  letter-spacing: 0.01em;
  white-space: nowrap;
}

.ui-badge--xs {
  padding: 1px 6px;
  font-size: var(--text-2xs);
}

.ui-badge--md {
  padding: 4px 10px;
  font-size: var(--text-sm);
}

.ui-badge--tag {
  border-radius: var(--radius-pill);
}

.ui-badge--accent {
  border-color: var(--color-accent);
  background: var(--color-accent-wash);
  color: var(--color-accent-strong);
}

.ui-badge--success {
  border-color: var(--state-success-line);
  background: rgba(31, 107, 79, 0.07);
  color: var(--state-success-text);
}

.ui-badge--warning {
  border-color: var(--state-warning-line);
  background: rgba(138, 90, 18, 0.07);
  color: var(--state-warning-text);
}

.ui-badge--danger {
  border-color: var(--color-danger-line);
  background: var(--color-danger-wash);
  color: var(--color-danger-text);
}

.ui-badge--info {
  border-color: var(--state-info-line);
  background: rgba(47, 93, 138, 0.07);
  color: var(--state-info-text);
}

.ui-badge__dot {
  width: 6px;
  height: 6px;
  flex: none;
  border-radius: 50%;
  background: currentColor;
}

@media (forced-colors: active) {
  .ui-badge {
    border-color: CanvasText;
    color: CanvasText;
    background: Canvas;
    forced-color-adjust: none;
  }

  /* 强制色下用边框样式区分状态，颜色不可靠 */
  .ui-badge--danger {
    border-style: double;
  }

  .ui-badge--warning {
    border-style: dashed;
  }
}
</style>
