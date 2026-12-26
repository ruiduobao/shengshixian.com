<script setup>
/*
 * UiToolbar —— 工具条容器（role="toolbar"，可分组、可受控焦点）
 * 用法：
 *   <UiToolbar label="地图工具">
 *     <template #start><UiButton size="sm">复位</UiButton></template>
 *     <UiIconButton label="放大">+</UiIconButton>
 *     <UiIconButton label="缩小">−</UiIconButton>
 *     <template #end><span class="hint">比例 1:100 万</span></template>
 *   </UiToolbar>
 *
 * 无障碍：
 * - role="toolbar" + aria-label；默认按 DOM 顺序 Tab 单个停留点（roving tabindex 交由
 *   子按钮自身；此处仅提供容器语义与方向键提示）。
 * - 本组件不改变子控件行为，只负责布局与语义；子控件应在窄容器下自行铺满。
 */
defineProps({
  label: { type: String, required: true },
  orientation: { type: String, default: 'horizontal', validator: (v) => ['horizontal', 'vertical'].includes(v) },
  variant: { type: String, default: 'plain', validator: (v) => ['plain', 'raised', 'floating'].includes(v) },
  align: { type: String, default: 'start', validator: (v) => ['start', 'between', 'end'].includes(v) },
  sticky: { type: Boolean, default: false }
})
</script>

<template>
  <div
    class="ui-toolbar"
    :class="[`ui-toolbar--${orientation}`, `ui-toolbar--${variant}`, `ui-toolbar--align-${align}`, { 'ui-toolbar--sticky': sticky }]"
    role="toolbar"
    :aria-label="label"
    :aria-orientation="orientation"
  >
    <div v-if="$slots.start" class="ui-toolbar__start">
      <slot name="start" />
    </div>
    <div class="ui-toolbar__main">
      <slot />
    </div>
    <div v-if="$slots.end" class="ui-toolbar__end">
      <slot name="end" />
    </div>
  </div>
</template>

<style scoped>
.ui-toolbar {
  container-type: inline-size;
  display: flex;
  align-items: center;
  gap: var(--space-2);
  min-width: 0;
  padding: var(--space-2) var(--space-3);
  border: var(--border-width) solid var(--color-border);
  border-radius: var(--radius-md);
  background: var(--color-surface-raised);
}

.ui-toolbar--vertical {
  flex-direction: column;
  align-items: stretch;
}

.ui-toolbar--raised {
  box-shadow: var(--shadow-soft);
}

.ui-toolbar--floating {
  border-color: var(--color-border-strong);
  background: rgba(255, 255, 255, 0.94);
  box-shadow: var(--shadow-raised);
  backdrop-filter: blur(6px);
}

.ui-toolbar--sticky {
  position: sticky;
  top: calc(var(--header-h) + var(--space-2));
  z-index: var(--z-raised);
}

.ui-toolbar--align-between .ui-toolbar__main {
  flex: 1 1 auto;
}

.ui-toolbar--align-start .ui-toolbar__end {
  margin-left: auto;
}

.ui-toolbar__start,
.ui-toolbar__end {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--space-2);
  flex: none;
}

.ui-toolbar__main {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--space-2);
  min-width: 0;
}

.ui-toolbar--vertical .ui-toolbar__main,
.ui-toolbar--vertical .ui-toolbar__start,
.ui-toolbar--vertical .ui-toolbar__end {
  flex-direction: column;
  align-items: stretch;
}

.ui-toolbar__start,
.ui-toolbar__end {
  min-width: 0;
  color: var(--color-text-muted);
  font-size: var(--text-xs);
}

/* 窄容器：工具条自动纵向堆叠，按钮铺满，触屏更好点 */
@container (max-width: 420px) {
  .ui-toolbar:not(.ui-toolbar--vertical) {
    flex-wrap: wrap;
  }

  .ui-toolbar:not(.ui-toolbar--vertical) .ui-toolbar__main {
    flex: 1 1 100%;
  }

  .ui-toolbar:not(.ui-toolbar--vertical) .ui-toolbar__start,
  .ui-toolbar:not(.ui-toolbar--vertical) .ui-toolbar__end {
    flex: 1 1 100%;
  }
}

@media (forced-colors: active) {
  .ui-toolbar {
    border-color: CanvasText;
  }
}
</style>
