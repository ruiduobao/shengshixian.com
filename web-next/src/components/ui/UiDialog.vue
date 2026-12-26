<script setup>
/*
 * UiDialog —— 基于原生 <dialog> 的模态对话框
 * 用法：
 *   <UiDialog v-model="open" title="修订详情" size="lg" @close="open=false">
 *     <p>……</p>
 *     <template #actions><UiButton variant="primary" @click="open=false">完成</UiButton></template>
 *   </UiDialog>
 *
 * 为什么用原生 <dialog>：
 * - 焦点托管（focus trap）、Esc 关闭、背景 inert、aria-modal 语义全部由浏览器实现，
 *   不手写 focus trap（手写版在 iframe/shadow DOM/读屏下经常失灵）。
 * - `closedby="any"` 声明“点击遮罩也可关闭”（Chrome 133+）；不支持时回退为
 *   手动判定 backdrop 点击，行为一致。
 * - 初始 focus 落在第一个可聚焦元素（section 自带 tabindex=-1，天然兜底）。
 * - 关闭后焦点归还到触发元素（浏览器行为 + 我们的 restoreFocus 兜底）。
 *
 * 注意：本组件不修改任何路由/业务逻辑，只负责呈现。
 */
import { nextTick, onBeforeUnmount, onMounted, ref, useId, watch } from 'vue'

const props = defineProps({
  modelValue: { type: Boolean, default: false },
  title: { type: String, required: true },
  description: { type: String, default: '' },
  size: { type: String, default: 'md', validator: (v) => ['sm', 'md', 'lg', 'full'].includes(v) },
  closeLabel: { type: String, default: '关闭对话框' },
  dismissible: { type: Boolean, default: true },
  labelledBy: { type: String, default: '' }
})

const emit = defineEmits(['update:modelValue', 'close', 'open'])

const dialogEl = ref(null)
const headingId = `ui-dialog-title-${useId()}`
const descId = `ui-dialog-desc-${useId()}`
let lastFocused = null

watch(
  () => props.modelValue,
  (open) => {
    const el = dialogEl.value
    if (!el) return
    if (open) {
      lastFocused = typeof document !== 'undefined' ? document.activeElement : null
      if (!el.open) {
        // showModal 会锁定背景与转移焦点；不支持的旧浏览器退化为普通显示
        if (typeof el.showModal === 'function') el.showModal()
        else el.setAttribute('open', '')
      }
      emit('open')
      nextTick(() => {
        if (!el.open) return
        const focusTarget =
          el.querySelector('[autofocus]') ||
          el.querySelector('[data-autofocus]') ||
          el.querySelector('input, select, textarea, button, a[href]') ||
          el
        focusTarget.focus?.({ preventScroll: true })
      })
    } else if (el.open) {
      if (typeof el.close === 'function') el.close()
      else el.removeAttribute('open')
    }
  },
  // 首次挂载即 open=true（如路由直接打开）时也要先 showModal，不能只等后续变化
  { immediate: true }
)

// 首次挂载时 ref 尚未赋值，watch 的 immediate 会提前返回；
// 因此挂载后再补一次：若初始 modelValue 已是 true，直接 showModal。
onMounted(() => {
  if (!props.modelValue) return
  const el = dialogEl.value
  if (!el || el.open) return
  lastFocused = typeof document !== 'undefined' ? document.activeElement : null
  if (typeof el.showModal === 'function') el.showModal()
  else el.setAttribute('open', '')
  emit('open')
})

// 记录关闭原因，供 close 事件消费者区分（Esc / 遮罩 / 按钮 / 外部 v-model）
let closeReason = 'external'

function onCancel(event) {
  // Esc 或 closedby 触发的 cancel。
  // dismissible：交给浏览器默认行为关闭（随后 close 事件同步 v-model），避免双重 emit；
  // 不可关闭时阻止默认，保持对话框开启。
  if (!props.dismissible) {
    event.preventDefault()
    return
  }
  closeReason = 'cancel'
}

function onNativeClose() {
  // 统一出口：无论由 Esc、遮罩、按钮还是外部 v-model 触发，都在这里收敛状态
  emit('update:modelValue', false)
  emit('close', closeReason)
  closeReason = 'external'
  const restore = lastFocused
  lastFocused = null
  if (restore && typeof restore.focus === 'function' && document.contains(restore)) {
    restore.focus({ preventScroll: true })
  }
}

function requestClose(reason) {
  if (!props.dismissible) return
  closeReason = reason
  // 只改受控值；真正的 DOM 关闭与 close 事件由上面的 watch + onNativeClose 完成
  emit('update:modelValue', false)
}

function onBackdropClick(event) {
  // 仅在点击 <dialog> 自身（即遮罩区域）时关闭；支持 closedby 的浏览器由浏览器处理
  if (event.target === dialogEl.value) requestClose('backdrop')
}

onBeforeUnmount(() => {
  const el = dialogEl.value
  if (el && el.open && typeof el.close === 'function') el.close()
})
</script>

<template>
  <dialog
    ref="dialogEl"
    class="ui-dialog"
    :class="`ui-dialog--${size}`"
    :aria-labelledby="labelledBy || headingId"
    :aria-describedby="description ? descId : undefined"
    :closedby="dismissible ? 'any' : 'closerequest'"
    @cancel="onCancel"
    @close="onNativeClose"
    @click="onBackdropClick"
  >
    <section class="ui-dialog__surface" tabindex="-1">
      <header class="ui-dialog__header">
        <h2 :id="headingId" class="ui-dialog__title">{{ title }}</h2>
        <button
          v-if="dismissible"
          type="button"
          class="ui-dialog__close"
          :aria-label="closeLabel"
          @click="requestClose('button')"
        >
          <span aria-hidden="true">×</span>
        </button>
      </header>
      <p v-if="description" :id="descId" class="ui-dialog__description">{{ description }}</p>
      <div class="ui-dialog__body">
        <slot />
      </div>
      <footer v-if="$slots.actions" class="ui-dialog__actions">
        <slot name="actions" />
      </footer>
    </section>
  </dialog>
</template>

<style scoped>
.ui-dialog {
  /* 原生 dialog 的 ::backdrop 与 margin 需要显式重置，避免被 UA 样式拖偏 */
  width: min(100% - 32px, 560px);
  max-height: calc(100dvh - 48px);
  padding: 0;
  border: 0;
  border-radius: var(--radius-dialog);
  background: var(--color-surface-raised);
  color: var(--color-text);
  box-shadow: var(--shadow-overlay);
  overflow: clip;
}

.ui-dialog--sm {
  width: min(100% - 32px, 420px);
}

.ui-dialog--lg {
  width: min(100% - 32px, 820px);
}

.ui-dialog--full {
  width: calc(100% - 32px);
  height: calc(100dvh - 48px);
}

.ui-dialog::backdrop {
  background: var(--color-surface-overlay);
  backdrop-filter: blur(3px);
}

.ui-dialog[open] {
  /* 顶部对齐比居中更适合长表单，避免正文被顶出视口 */
  margin-block: clamp(24px, 8vh, 72px) auto;
}

.ui-dialog__surface {
  display: flex;
  flex-direction: column;
  max-height: calc(100dvh - 48px);
  outline: none;
}

.ui-dialog--full .ui-dialog__surface {
  height: 100%;
}

.ui-dialog__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-3);
  padding: var(--space-5) var(--space-6) var(--space-3);
}

.ui-dialog__title {
  margin: 0;
  font-family: var(--font-serif);
  font-size: var(--text-xl);
  font-weight: var(--font-weight-semibold);
  line-height: var(--leading-tight);
  text-wrap: balance;
}

.ui-dialog__close {
  display: inline-grid;
  place-items: center;
  width: var(--target-touch);
  height: var(--target-touch);
  margin: -6px -8px -6px 0;
  flex: none;
  border: 0;
  border-radius: var(--radius-pill);
  background: transparent;
  color: var(--color-text-secondary);
  font-size: 24px;
  line-height: 1;
  cursor: pointer;
  transition: background-color var(--duration-base) var(--ease-standard);
}

.ui-dialog__close:hover {
  background: var(--color-ink-wash);
  color: var(--color-text);
}

.ui-dialog__close:focus-visible {
  outline: var(--focus-ring-width) solid var(--color-focus-ring);
  outline-offset: var(--focus-ring-offset);
}

.ui-dialog__description {
  margin: 0;
  padding: 0 var(--space-6) var(--space-2);
  color: var(--color-text-muted);
  font-size: var(--text-sm);
  line-height: var(--leading-snug);
  text-wrap: pretty;
}

.ui-dialog__body {
  padding: var(--space-3) var(--space-6) var(--space-6);
  overflow-y: auto;
  overscroll-behavior: contain;
  min-height: 0;
}

.ui-dialog__actions {
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: var(--space-2);
  padding: var(--space-4) var(--space-6);
  border-top: var(--border-width) solid var(--color-border);
  background: var(--color-surface-sunken);
}

@media (max-width: 520px) {
  .ui-dialog,
  .ui-dialog--sm,
  .ui-dialog--lg {
    width: calc(100% - 16px);
    max-height: calc(100dvh - 16px);
  }

  .ui-dialog[open] {
    margin-block: 8px auto;
  }

  .ui-dialog__header {
    padding: var(--space-4) var(--space-4) var(--space-2);
  }

  .ui-dialog__description,
  .ui-dialog__body,
  .ui-dialog__actions {
    padding-inline: var(--space-4);
  }
}

@media (prefers-reduced-motion: reduce) {
  .ui-dialog__close {
    transition: none;
  }
}

@media (forced-colors: active) {
  .ui-dialog {
    border: 1px solid CanvasText;
  }

  .ui-dialog::backdrop {
    background: Canvas;
  }

  .ui-dialog__close:focus-visible {
    outline-color: Highlight;
  }
}
</style>
