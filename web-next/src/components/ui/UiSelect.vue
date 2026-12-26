<script setup>
/*
 * UiSelect —— 原生 select 的轻量包装（不引入自定义下拉，保留原生无障碍）
 * 用法：
 *   <UiSelect v-model="year" :options="years" label="年份" />
 *   <UiSelect v-model="level" :options="[{value:'county',label:'县级'}]" placeholder="请选择" />
 *   <UiSelect v-model="y" :error="err" described-by="..." />
 *
 * options 接受三种形态：
 *   [2026, 2025]                     —— 数字/字符串，label 与 value 相同
 *   [{ value, label, disabled }]     —— 对象
 *   [['a','A']]                       —— 二元组
 * 空值占位用 placeholder（渲染为 disabled 选项）。
 * 说明：不手写下拉弹层；原生 select 在移动端弹出系统选择器，可访问性最好。
 */
import { computed, useId } from 'vue'

const props = defineProps({
  modelValue: { type: [String, Number, Boolean, null], default: '' },
  options: { type: Array, default: () => [] },
  label: { type: String, default: '' },
  placeholder: { type: String, default: '' },
  hint: { type: String, default: '' },
  error: { type: String, default: '' },
  disabled: { type: Boolean, default: false },
  required: { type: Boolean, default: false },
  id: { type: String, default: '' },
  name: { type: String, default: undefined },
  size: { type: String, default: 'md', validator: (v) => ['sm', 'md', 'lg'].includes(v) },
  describedBy: { type: String, default: undefined }
})

const emit = defineEmits(['update:modelValue', 'change'])

const autoId = useId()
const selectId = computed(() => props.id || `ui-select-${autoId}`)
const normalized = computed(() => {
  const out = []
  for (const item of props.options) {
    if (Array.isArray(item)) {
      out.push({ value: item[0], label: item[1] ?? String(item[0]), disabled: false })
    } else if (item !== null && typeof item === 'object') {
      out.push({
        value: item.value,
        label: item.label ?? item.text ?? String(item.value),
        disabled: Boolean(item.disabled)
      })
    } else {
      out.push({ value: item, label: String(item), disabled: false })
    }
  }
  return out
})

const descIds = computed(() => {
  const ids = []
  if (props.hint) ids.push(`${selectId.value}-hint`)
  if (props.error) ids.push(`${selectId.value}-error`)
  if (props.describedBy) ids.push(props.describedBy)
  return ids.length ? ids.join(' ') : undefined
})

function onChange(event) {
  emit('update:modelValue', event.target.value)
  emit('change', event.target.value, event)
}
</script>

<template>
  <div class="ui-select" :class="{ 'ui-select--invalid': error }">
    <label v-if="label" :for="selectId" class="ui-select__label">
      {{ label }}
      <span v-if="required" class="ui-select__required" aria-hidden="true">*</span>
    </label>
    <div class="ui-select__control">
      <select
        :id="selectId"
        :name="name"
        :value="modelValue"
        :disabled="disabled"
        :required="required"
        :aria-invalid="error ? 'true' : undefined"
        :aria-describedby="descIds"
        :class="`ui-select__native ui-select__native--${size}`"
        @change="onChange"
      >
        <option v-if="placeholder" value="" disabled>{{ placeholder }}</option>
        <option
          v-for="(option, index) in normalized"
          :key="`${option.value}-${index}`"
          :value="option.value"
          :disabled="option.disabled"
        >{{ option.label }}</option>
      </select>
      <svg class="ui-select__chevron" viewBox="0 0 16 16" aria-hidden="true" focusable="false">
        <path d="M3.5 6l4.5 4.5L12.5 6" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" />
      </svg>
    </div>
    <p v-if="hint" :id="`${selectId}-hint`" class="ui-select__hint">{{ hint }}</p>
    <p v-if="error" :id="`${selectId}-error`" class="ui-select__error" role="alert" aria-live="polite">{{ error }}</p>
  </div>
</template>

<style scoped>
.ui-select {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
}

.ui-select__label {
  font-size: var(--text-xs);
  font-weight: var(--font-weight-semibold);
  color: var(--color-text-secondary);
}

.ui-select__required {
  margin-left: 2px;
  color: var(--color-danger-text);
}

.ui-select__control {
  position: relative;
  display: flex;
  min-width: 0;
}

.ui-select__native {
  width: 100%;
  min-height: var(--control-height);
  padding: 0 30px 0 10px;
  border: var(--border-width) solid var(--color-border-control);
  border-radius: var(--radius-control);
  background: var(--color-surface-raised);
  color: var(--color-text);
  font-family: inherit;
  font-size: var(--text-sm);
  font-variant-numeric: tabular-nums;
  cursor: pointer;
  appearance: none;
  -webkit-appearance: none;
  transition: border-color var(--duration-base) var(--ease-standard);
}

.ui-select__native--sm {
  min-height: 32px;
  font-size: var(--text-xs);
}

.ui-select__native--lg {
  min-height: var(--target-touch);
  font-size: var(--text-base);
}

.ui-select__native:hover:not(:disabled) {
  border-color: var(--color-text-muted);
}

.ui-select__native:focus-visible {
  outline: var(--focus-ring-width) solid var(--color-focus-ring);
  outline-offset: var(--focus-ring-offset);
}

.ui-select__native:disabled {
  color: var(--color-text-muted);
  background: var(--color-surface-sunken);
  cursor: not-allowed;
}

.ui-select__chevron {
  position: absolute;
  right: 9px;
  top: 50%;
  width: 16px;
  height: 16px;
  translate: 0 -50%;
  color: var(--color-text-muted);
  pointer-events: none;
}

.ui-select--invalid .ui-select__native {
  border-color: var(--color-danger-line);
}

.ui-select__hint {
  margin: 0;
  font-size: var(--text-xs);
  color: var(--color-text-muted);
}

.ui-select__error {
  margin: 0;
  font-size: var(--text-xs);
  font-weight: var(--font-weight-medium);
  color: var(--color-danger-text);
}

@media (forced-colors: active) {
  .ui-select__native {
    border-color: ButtonText;
    appearance: auto;
    -webkit-appearance: auto;
  }

  .ui-select__chevron {
    display: none;
  }
}
</style>
