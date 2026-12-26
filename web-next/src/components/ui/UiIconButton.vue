<script setup>
/*
 * UiIconButton —— 图标按钮（必须提供 label；可见文字可省略）
 * 用法：
 *   <UiIconButton label="关闭" @click="close"><span aria-hidden="true">×</span></UiIconButton>
 *   <UiIconButton label="放大" :href="...">svg</UiIconButton>
 *
 * 无障碍：
 * - label 会写入 aria-label；若传入 title 也会一并透传。
 * - 图标内容请自行加 aria-hidden，避免被读屏重复朗读。
 * - 触屏最小 44px；桌面 36px（通过 size 控制）。
 */
import { computed } from 'vue'

const props = defineProps({
  label: { type: String, required: true },
  size: { type: String, default: 'md', validator: (v) => ['sm', 'md', 'lg'].includes(v) },
  href: { type: String, default: '' },
  target: { type: String, default: undefined },
  type: { type: String, default: 'button' },
  muted: { type: Boolean, default: false },
  disabled: { type: Boolean, default: false }
})

const tag = computed(() => (props.href ? 'a' : 'button'))
const rel = computed(() =>
  props.href && props.target ? 'noopener noreferrer' : undefined
)
</script>

<template>
  <component
    :is="tag"
    class="ui-icon-btn"
    :class="[`ui-icon-btn--${size}`, { 'ui-icon-btn--muted': muted }]"
    :href="href || undefined"
    :target="href ? target : undefined"
    :rel="rel"
    :type="href ? undefined : type"
    :disabled="href ? undefined : disabled"
    :aria-label="label"
    :aria-disabled="href && disabled ? 'true' : undefined"
    :title="label"
  >
    <slot />
  </component>
</template>

<style scoped>
.ui-icon-btn {
  display: inline-grid;
  place-items: center;
  width: var(--control-height);
  height: var(--control-height);
  padding: 0;
  border: var(--border-width) solid transparent;
  border-radius: var(--radius-pill);
  background: transparent;
  color: var(--color-text-secondary);
  font: inherit;
  line-height: 1;
  cursor: pointer;
  transition: color var(--duration-base) var(--ease-standard),
    background-color var(--duration-base) var(--ease-standard),
    border-color var(--duration-base) var(--ease-standard);
}

/* 图标由调用方通过默认插槽传入，scoped 样式必须用 :deep 才能命中插槽内容 */
.ui-icon-btn :deep(svg) {
  width: 18px;
  height: 18px;
}

.ui-icon-btn--sm {
  width: 32px;
  height: 32px;
}

.ui-icon-btn--sm :deep(svg) {
  width: 16px;
  height: 16px;
}

.ui-icon-btn--lg {
  width: var(--target-touch);
  height: var(--target-touch);
}

.ui-icon-btn--muted {
  color: var(--color-text-muted);
}

.ui-icon-btn:hover {
  color: var(--color-text);
  background: var(--color-ink-wash);
}

.ui-icon-btn:active {
  background: var(--color-accent-wash-strong);
}

.ui-icon-btn:focus-visible {
  outline: var(--focus-ring-width) solid var(--color-focus-ring);
  outline-offset: var(--focus-ring-offset);
}

.ui-icon-btn:disabled,
.ui-icon-btn[aria-disabled="true"] {
  opacity: 0.5;
  cursor: not-allowed;
}

@media (forced-colors: active) {
  .ui-icon-btn {
    border-color: ButtonText;
  }

  .ui-icon-btn:focus-visible {
    outline-color: Highlight;
  }
}
</style>
