<script setup>
/*
 * UiField —— 表单字段容器（label + 控件插槽 + 描述/错误）
 * 用法：
 *   <UiField id="year" label="年份" description="按公开目录列出" :error="yearError">
 *     <template #default="{ ids }">
 *       <select :id="ids.input" :aria-describedby="ids.describedBy" :aria-invalid="ids.invalid">
 *         ...
 *       </select>
 *     </template>
 *   </UiField>
 *
 * 设计要点：
 * - 用作用域插槽下发 ids.input / ids.describedBy / ids.invalid，避免每个页面手写 id。
 * - 描述与错误各自有独立 id，错误存在时两者都挂到 aria-describedby（读屏能读到原因）。
 * - 错误用 role="alert" + aria-live，出现即播报；颜色之外辅以图标字形，不依赖单一颜色。
 * - 支持 required 星号（视觉）+ 读屏由控件自身的 required/aria-required 表达。
 */
import { computed, useId } from 'vue'

const props = defineProps({
  id: { type: String, default: '' },
  label: { type: String, required: true },
  description: { type: String, default: '' },
  error: { type: String, default: '' },
  hint: { type: String, default: '' },
  required: { type: Boolean, default: false },
  hideLabel: { type: Boolean, default: false },
  labelTag: { type: String, default: 'label' }
})

const autoId = useId()
const baseId = computed(() => props.id || `ui-field-${autoId}`)
const ids = computed(() => {
  const descIds = []
  if (props.description) descIds.push(`${baseId.value}-desc`)
  if (props.hint) descIds.push(`${baseId.value}-hint`)
  if (props.error) descIds.push(`${baseId.value}-error`)
  return {
    input: baseId.value,
    label: `${baseId.value}-label`,
    description: props.description ? `${baseId.value}-desc` : undefined,
    hint: props.hint ? `${baseId.value}-hint` : undefined,
    error: props.error ? `${baseId.value}-error` : undefined,
    describedBy: descIds.length ? descIds.join(' ') : undefined,
    invalid: props.error ? 'true' : undefined
  }
})
</script>

<template>
  <div class="ui-field" :class="{ 'ui-field--invalid': error, 'ui-field--required': required }">
    <component
      :is="labelTag"
      v-if="!hideLabel"
      :id="ids.label"
      :for="labelTag === 'label' ? ids.input : undefined"
      class="ui-field__label"
    >
      {{ label }}
      <span v-if="required" class="ui-field__required" aria-hidden="true">*</span>
    </component>
    <p v-if="description" :id="ids.description" class="ui-field__description">{{ description }}</p>

    <div class="ui-field__control">
      <slot :ids="ids" />
    </div>

    <p v-if="hint" :id="ids.hint" class="ui-field__hint">{{ hint }}</p>
    <p v-if="error" :id="ids.error" class="ui-field__error" role="alert" aria-live="polite">
      <span class="ui-field__error-icon" aria-hidden="true">!</span>
      <span>{{ error }}</span>
    </p>
  </div>
</template>

<style scoped>
.ui-field {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
}

.ui-field__label {
  font-size: var(--text-xs);
  font-weight: var(--font-weight-semibold);
  letter-spacing: var(--tracking-normal);
  color: var(--color-text-secondary);
}

.ui-field__required {
  margin-left: 2px;
  color: var(--color-danger-text);
}

.ui-field__description,
.ui-field__hint {
  margin: 0;
  font-size: var(--text-xs);
  line-height: var(--leading-snug);
  color: var(--color-text-muted);
  text-wrap: pretty;
}

.ui-field__control {
  min-width: 0;
}

/* 控件通用外观只作用于 slot 里“没有自带样式”的原生控件。
   必须用 :slotted()：插槽内容不带父组件的 data-v 属性，普通后代选择器不会命中。
   :where() 把特异性压到 0，因此页面/组件自带样式（如 UiSelect）仍然覆盖这里。 */
.ui-field__control :slotted(:where(select, input, textarea)) {
  width: 100%;
  min-height: var(--control-height);
  padding: 0 10px;
  border: var(--border-width) solid var(--color-border-control);
  border-radius: var(--radius-control);
  background: var(--color-surface-raised);
  color: var(--color-text);
  font: inherit;
  font-size: var(--text-sm);
}

.ui-field__control :slotted(:where(select, input, textarea):focus-visible) {
  outline: var(--focus-ring-width) solid var(--color-focus-ring);
  outline-offset: var(--focus-ring-offset);
}

.ui-field--invalid .ui-field__control :slotted(:where(select, input, textarea)) {
  border-color: var(--color-danger-line);
}

.ui-field__error {
  display: flex;
  align-items: baseline;
  gap: 6px;
  margin: 0;
  font-size: var(--text-xs);
  font-weight: var(--font-weight-medium);
  line-height: var(--leading-snug);
  color: var(--color-danger-text);
}

.ui-field__error-icon {
  display: inline-grid;
  place-items: center;
  width: 14px;
  height: 14px;
  flex: none;
  border: 1px solid currentColor;
  border-radius: 50%;
  font-size: 9px;
  font-weight: var(--font-weight-bold);
}

@media (forced-colors: active) {
  .ui-field__control :slotted(:where(select, input, textarea)) {
    border-color: ButtonText;
  }

  .ui-field__error-icon {
    border-color: CanvasText;
  }
}
</style>
