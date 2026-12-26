<script setup>
/*
 * UiButton —— 统一按钮/链接按钮
 * 用法：
 *   <UiButton variant="primary" @click="save">保存</UiButton>
 *   <UiButton href="/download/" variant="secondary">下载</UiButton>
 *   <UiButton variant="quiet" size="sm">取消</UiButton>
 *
 * 约定：
 * - 传 href 时渲染 <a>（语义为跳转），否则渲染 <button type="button">。
 * - 触摸目标：md/lg 高度 36/44px；sm 为 32px，仅用于非触屏密集工具条。
 * - leave 无障碍属性原样透传（aria-*、disabled、type 等）。
 */
import { computed } from 'vue'

const props = defineProps({
  variant: {
    type: String,
    default: 'secondary',
    validator: (v) => ['primary', 'secondary', 'quiet', 'ghost', 'danger'].includes(v)
  },
  size: { type: String, default: 'md', validator: (v) => ['sm', 'md', 'lg'].includes(v) },
  href: { type: String, default: '' },
  target: { type: String, default: undefined },
  rel: { type: String, default: undefined },
  block: { type: Boolean, default: false },
  type: { type: String, default: 'button' },
  disabled: { type: Boolean, default: false },
  loading: { type: Boolean, default: false }
})

const isLink = computed(() => Boolean(props.href))
const tag = computed(() => (isLink.value ? 'a' : 'button'))
const safeRel = computed(() => {
  if (!isLink.value || !props.target) return props.rel
  return props.rel || 'noopener noreferrer'
})
</script>

<template>
  <component
    :is="tag"
    class="ui-btn"
    :class="[`ui-btn--${variant}`, `ui-btn--${size}`, { 'ui-btn--block': block, 'is-loading': loading }]"
    :href="isLink ? href : undefined"
    :target="isLink ? target : undefined"
    :rel="safeRel"
    :type="isLink ? undefined : type"
    :disabled="isLink ? undefined : disabled || loading"
    :aria-busy="loading ? 'true' : undefined"
    :aria-disabled="isLink && (disabled || loading) ? 'true' : undefined"
  >
    <span v-if="loading" class="ui-btn__spinner" aria-hidden="true" />
    <span class="ui-btn__label"><slot /></span>
  </component>
</template>

<style scoped>
.ui-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: var(--space-2);
  min-height: var(--control-height);
  padding: 0 14px;
  border: var(--border-width) solid var(--color-text);
  border-radius: var(--radius-control);
  background: transparent;
  color: var(--color-text);
  font-family: var(--font-sans);
  font-size: var(--text-sm);
  font-weight: var(--font-weight-semibold);
  line-height: var(--leading-snug);
  text-align: center;
  text-decoration: none;
  cursor: pointer;
  transition: background-color var(--duration-base) var(--ease-standard),
    border-color var(--duration-base) var(--ease-standard),
    color var(--duration-base) var(--ease-standard),
    box-shadow var(--duration-base) var(--ease-standard);
}

.ui-btn--sm {
  min-height: 32px;
  padding-inline: 10px;
  font-size: var(--text-xs);
}

.ui-btn--md {
  min-height: var(--control-height);
}

.ui-btn--lg {
  min-height: var(--target-touch);
  padding-inline: var(--space-4);
  font-size: var(--text-base);
}

.ui-btn--block {
  display: flex;
  width: 100%;
}

.ui-btn:hover {
  background: var(--color-ink-wash);
  color: var(--color-text);
}

.ui-btn:active {
  background: var(--color-accent-wash-strong);
}

.ui-btn--primary {
  border-color: var(--color-accent-strong);
  background: var(--color-accent-strong);
  color: var(--color-accent-contrast);
}

.ui-btn--primary:hover {
  border-color: var(--color-text);
  background: var(--color-text);
  color: var(--color-accent-contrast);
}

.ui-btn--quiet {
  border-color: transparent;
  color: var(--color-accent-strong);
}

.ui-btn--quiet:hover {
  border-color: transparent;
  background: var(--color-accent-wash);
  color: var(--color-accent-strong);
}

.ui-btn--ghost {
  border-color: transparent;
  background: var(--color-surface-raised);
  color: var(--color-text-secondary);
}

.ui-btn--ghost:hover {
  background: var(--color-accent-wash);
  color: var(--color-text);
}

.ui-btn--danger {
  border-color: var(--color-danger-line);
  color: var(--color-danger-text);
}

.ui-btn--danger:hover {
  background: var(--color-danger-wash);
  color: var(--color-danger-text);
}

.ui-btn:disabled,
.ui-btn[aria-disabled="true"] {
  opacity: 0.58;
  cursor: not-allowed;
}

.ui-btn:disabled:hover,
.ui-btn[aria-disabled="true"]:hover {
  background: transparent;
}

.ui-btn:focus-visible {
  outline: var(--focus-ring-width) solid var(--color-focus-ring);
  outline-offset: var(--focus-ring-offset);
}

/* 加载态：旋转指示 + aria-busy；尊重减少动态偏好 */
.ui-btn__spinner {
  width: 14px;
  height: 14px;
  flex: none;
  border: 2px solid currentColor;
  border-right-color: transparent;
  border-radius: 50%;
  animation: ui-btn-spin 0.7s linear infinite;
}

.ui-btn__label {
  min-width: 0;
}

@keyframes ui-btn-spin {
  to {
    transform: rotate(360deg);
  }
}

@media (prefers-reduced-motion: reduce) {
  .ui-btn__spinner {
    animation: none;
    border-right-color: currentColor;
    opacity: 0.6;
  }
}

@media (forced-colors: active) {
  .ui-btn {
    border-color: ButtonText;
  }

  .ui-btn:focus-visible {
    outline-color: Highlight;
  }
}
</style>
