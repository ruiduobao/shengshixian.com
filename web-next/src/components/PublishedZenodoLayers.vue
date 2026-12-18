<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'
import published from '../published/published-zenodo-22179207.json'

const levels = [
  { value: 'province', label: '省级' },
  { value: 'prefecture', label: '地级' },
  { value: 'county', label: '县级' }
]
const years = Array.from({ length: 27 }, (_, i) => 2026 - i)
const year = ref(null)
const level = ref('province')
const requestedYear = ref(null)
function readYear() {
  const values = new URLSearchParams(window.location.search).getAll('year')
  const raw = values.length === 1 ? values[0] : ''
  const value = /^\d{4}$/.test(raw) ? Number(raw) : null
  requestedYear.value = value
  year.value = value >= 2000 && value <= 2026 ? value : null
}
onMounted(() => { readYear(); window.addEventListener('popstate', readYear) })
onUnmounted(() => window.removeEventListener('popstate', readYear))
const selected = computed(() => published.layers.find(row =>
  row.year === Number(year.value) && row.level === level.value && row.format === 'gpkg'
))
const size = computed(() => selected.value ? (selected.value.bytes / 1048576).toFixed(1) + ' MiB' : '')
</script>

<template>
  <section class="published-layers" aria-labelledby="published-layers-title">
    <h2 id="published-layers-title">出版版本 · 逐年三级原文件</h2>
    <p>CTAmap v2.0（2000–2026），直接下载 Zenodo 出版记录中的 GeoPackage，保留该版本的坐标和字段。研究版及修正另列。</p>
    <p v-if="year === null && requestedYear !== null && (requestedYear < 2000 || requestedYear > 2026)" role="status">{{ requestedYear }} 年不在出版版本范围内；请选择 2000–2026 年。</p>
    <div class="published-layers__controls">
      <label for="published-year">年份</label>
      <select id="published-year" v-model.number="year">
        <option :value="null" disabled>请选择年份</option>
        <option v-for="item in years" :key="item" :value="item">{{ item }}</option>
      </select>
      <label for="published-level">层级</label>
      <select id="published-level" v-model="level">
        <option v-for="item in levels" :key="item.value" :value="item.value">{{ item.label }}</option>
      </select>
    </div>
    <template v-if="selected">
      <a class="published-layers__download" :href="selected.url" target="_blank" rel="noopener noreferrer">下载 {{ year }} 年{{ levels.find(item => item.value === level)?.label }} GeoPackage</a>
      <p class="published-layers__details">{{ selected.filename }} · {{ size }} · {{ selected.bytes }} 字节<br>记录 MD5：<code>{{ selected.record_md5 }}</code></p>
    </template>
    <p v-else-if="requestedYear === null" role="status">请选择 2000–2026 年。</p>
    <p>引用与 CC BY 4.0 许可见<a :href="published.doi" target="_blank" rel="noopener noreferrer">出版记录</a>；村级等第三方输入的衍生权利仍待核实。</p>
  </section>
</template>

<style scoped>
.published-layers { margin: 1.5rem 0; padding: 1rem; border: 1px solid #ccd6e0; border-radius: .5rem; }
.published-layers__controls { display: flex; flex-wrap: wrap; align-items: center; gap: .5rem; margin: .8rem 0; }
.published-layers__controls select { min-height: 2.75rem; min-width: 6rem; max-width: 100%; }
.published-layers__download { display: inline-block; padding: .5rem 0; overflow-wrap: anywhere; }
.published-layers__details { overflow-wrap: anywhere; font-size: .9em; }
@media (max-width: 480px) { .published-layers__controls { display: grid; grid-template-columns: auto minmax(0, 1fr); } .published-layers__controls select { width: 100%; } }
</style>
