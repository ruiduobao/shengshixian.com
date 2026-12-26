<script setup>
/* Alias 组件：UiTag 与 UiBadge 完全等价，仅语义命名不同（标签 vs 徽标）。 */
import UiBadge from './UiBadge.vue'

defineProps({
  tone: { type: String, default: 'neutral' },
  shape: { type: String, default: 'tag' },
  dot: { type: Boolean, default: false },
  size: { type: String, default: 'sm' }
})
</script>

<template>
  <UiBadge :tone="tone" :shape="shape" :dot="dot" :size="size"><slot /></UiBadge>
</template>
