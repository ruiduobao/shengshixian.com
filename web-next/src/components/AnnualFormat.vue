<script setup>
import { computed } from 'vue'

const props = defineProps({
  modelValue: { type: String, default: 'gpkg' },
  available: { type: Array, default: null },
  layer: { type: String, default: null },
  layers: { type: Array, default: null }
})
const emit = defineEmits(['update:modelValue'])
const allFormats = [
  { value: 'gpkg', label: 'GeoPackage' },
  { value: 'shp', label: 'Shapefile' },
  { value: 'kml', label: 'KML' },
  { value: 'geojson', label: 'GeoJSON' }
]
const formats = computed(() => {
  if (!Array.isArray(props.available)) return allFormats
  const allowed = new Set(props.available)
  return allFormats.filter((item) => allowed.has(item.value))
})
const LAYER_SCOPE_LABELS = { province: '省级', prefecture: '地级', county: '县级', maritime: '十段线' }
const scopeText = computed(() => {
  const layer = typeof props.layer === 'string' ? props.layer : ''
  if (Object.prototype.hasOwnProperty.call(LAYER_SCOPE_LABELS, layer)) {
    return `${LAYER_SCOPE_LABELS[layer]}数据`
  }
  const layers = Array.isArray(props.layers) ? props.layers : []
  const hasAdmin = ['province', 'prefecture', 'county'].every((code) => layers.includes(code))
  const hasMaritime = layers.includes('maritime')
  if (hasAdmin && hasMaritime) return '省、市、县、十段线四层数据'
  if (hasAdmin) return '省、市、县三级数据'
  if (hasMaritime) return '十段线数据'
  return '省、市、县三级数据'
})
</script>

<template>
  <fieldset class="annual-format">
    <legend>选择格式</legend>
    <div class="annual-format__options">
      <label v-for="format in formats" :key="format.value" :class="{ 'is-selected': modelValue === format.value }">
        <input type="radio" name="annual-format" :value="format.value" :checked="modelValue === format.value" @change="emit('update:modelValue', format.value)">
        <span>{{ format.label }}</span>
      </label>
    </div>
    <p>{{ scopeText }}<span v-if="modelValue !== 'gpkg'"> · ZIP 压缩包</span></p>
  </fieldset>
</template>

<style scoped>
.annual-format { margin: 0 0 16px; padding: 0; border: 0; min-width: 0; font-family: var(--font-sans); }
.annual-format legend { margin-bottom: 8px; color: var(--ink-muted, #6b7f8a); font-size: 11px; font-weight: 600; }
.annual-format__options { display: flex; flex-wrap: wrap; gap: 6px; }
.annual-format label { position: relative; padding: 6px 9px; border: 1px solid var(--line-strong, #cfc7b6); border-radius: var(--radius-control); color: var(--ink-soft, #3c5766); font-size: 12px; cursor: pointer; }
.annual-format label.is-selected { border-color: var(--teal-deep, #05635e); background: rgba(8, 127, 120, 0.08); color: var(--teal-deep, #05635e); font-weight: 600; }
.annual-format label:focus-within { outline: 2px solid var(--teal, #087f78); outline-offset: 2px; }
.annual-format input { position: absolute; opacity: 0; }
.annual-format p { margin: 8px 0 0; color: var(--ink-muted, #6b7f8a); font-size: 11px; line-height: 1.5; }
</style>
