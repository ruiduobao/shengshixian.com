<script setup>
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { imageBlob } from '../export/images.js'
import { kmlBlob } from '../export/kml.js'
import { shpBlob } from '../export/shp.js'

const props = defineProps({
  year: { type: [String, Number], default: '' },
  level: { type: String, default: '' },
  province: { type: [String, Number], default: '' },
  featureId: { type: [String, Number], default: '' },
  selectedOnly: { type: Boolean, default: false }
})

const fields = ['featureId', 'code', 'name', 'level', 'provinceCode', 'provinceName', 'year', 'kind']
const levels = { province: '省级', prefecture: '地级', county: '县级' }
const downloadFormats = [
  { key: 'geojson', label: '下载 GeoJSON', ext: 'geojson' },
  { key: 'jpg', label: '下载 JPG', ext: 'jpg' },
  { key: 'svg', label: '下载 SVG', ext: 'svg' },
  { key: 'kml', label: '下载 KML', ext: 'kml' },
  { key: 'shp', label: '下载 SHP（ZIP）', ext: 'zip' },
  { key: 'csv', label: '下载 CSV', ext: 'csv' }
]
const open = ref(false)
const scope = ref('region')
const format = ref('geojson')
const busy = ref(false)
const message = ref('')
const trigger = ref(null)
const dialog = ref(null)
const selectedFeature = ref(null)
const loadingFeature = ref(false)
const activeFormat = ref('')
let controller = null
let previousFocus = null
let requestId = 0

const yearText = computed(() => String(props.year ?? ''))
const provinceText = computed(() => String(props.province ?? ''))
const selectedId = computed(() => String(props.featureId ?? ''))
const validYear = computed(() => /^\d{4}$/.test(yearText.value) && Number(yearText.value) >= 1949 && Number(yearText.value) <= 2026)
const validRegion = computed(() => Boolean(levels[props.level]) && (/^\d{6}$/.test(provinceText.value) || provinceText.value === 'all'))
const scopeLabel = computed(() => provinceText.value === 'all' ? `全国${levels[props.level] || ''}` : '整省本级')
const downloadUrl = computed(() => `/api/download?${new URLSearchParams({ year: yearText.value })}`)
const titleText = computed(() => props.selectedOnly ? '下载所选区划' : '导出当前范围')
const eyebrowText = computed(() => props.selectedOnly ? 'CTAmap · 数据下载' : 'CTAmap · 数据导出')
const selectedLabel = computed(() => {
  const feature = selectedFeature.value
  if (!feature) return ''
  const { name, code } = feature.properties
  return [name, code].filter(value => value != null && String(value) !== '').join(' · ')
})
const canDownloadSelected = computed(() => Boolean(
  selectedFeature.value &&
  validYear.value &&
  validRegion.value &&
  selectedId.value &&
  String(selectedFeature.value.properties.featureId) === selectedId.value
))

function cancelRequest() {
  requestId++
  controller?.abort()
  controller = null
  busy.value = false
  loadingFeature.value = false
  activeFormat.value = ''
}

function show() {
  previousFocus = document.activeElement
  scope.value = 'region'
  format.value = 'geojson'
  message.value = ''
  selectedFeature.value = null
  open.value = true
  nextTick(() => dialog.value?.focus())
  if (!props.selectedOnly) return
  if (!validYear.value) { message.value = '请选择 1949—2026 年的有效年份。'; return }
  if (!validRegion.value) { message.value = '请选择有效的区划层级和省份范围。'; return }
  if (!selectedId.value) { message.value = '请先在地图上选中一个区划。'; return }
  loadSelectedFeature()
}

function close() {
  cancelRequest()
  selectedFeature.value = null
  open.value = false
  nextTick(() => {
    if (previousFocus?.isConnected && typeof previousFocus.focus === 'function') previousFocus.focus()
    else trigger.value?.focus()
  })
}

function onKeydown(event) {
  if (event.key === 'Escape') {
    event.preventDefault()
    close()
    return
  }
  if (event.key !== 'Tab' || !dialog.value) return
  const items = [...dialog.value.querySelectorAll('button:not([disabled]), input:not([disabled]), a[href]')].filter(item => item.getClientRects().length)
  if (!items.length) return
  if (event.shiftKey && (document.activeElement === items[0] || document.activeElement === dialog.value)) {
    event.preventDefault()
    items[items.length - 1].focus()
  } else if (!event.shiftKey && document.activeElement === items[items.length - 1]) {
    event.preventDefault()
    items[0].focus()
  }
}

function csvCell(value) {
  let text = value == null ? '' : String(value)
  // A leading apostrophe prevents spreadsheet applications from evaluating formulas.
  if (/^[\s\u0000-\u001f\u007f\ufeff]*[=+\-@]/.test(text)) text = `'${text}`
  return `"${text.replace(/"/g, '""')}"`
}

function cleanFeature(feature) {
  if (!feature || feature.type !== 'Feature' || !feature.properties || typeof feature.properties !== 'object' || Array.isArray(feature.properties)) throw new Error('返回的区划数据格式不正确，请稍后重试。')
  const properties = {}
  for (const field of fields) {
    const value = feature.properties[field]
    if (value != null && !['string', 'number', 'boolean'].includes(typeof value)) throw new Error('返回的区划属性格式不正确，请稍后重试。')
    properties[field] = value ?? null
  }
  if (properties.featureId == null || String(properties.featureId) === '') throw new Error('返回的区划缺少标识，无法导出。')
  const geometry = feature.geometry
  if (geometry == null) return { type: 'Feature', properties, geometry: null }
  if (typeof geometry !== 'object' || !['Polygon', 'MultiPolygon'].includes(geometry.type) || !Array.isArray(geometry.coordinates)) throw new Error('返回的区划几何格式不正确，请稍后重试。')
  // Empty coordinate trees have no boundary; retain the attributes as a null geometry.
  const isEmpty = node => Array.isArray(node) && node.every(isEmpty)
  if (isEmpty(geometry.coordinates)) return { type: 'Feature', properties, geometry: null }
  return { type: 'Feature', properties, geometry: { type: geometry.type, coordinates: geometry.coordinates } }
}

function safeFilenamePart(value, fallback) {
  const cleaned = String(value ?? '')
    .replace(/[\u0000-\u001f\u007f]/g, ' ')
    .replace(/[\\/:*?"<>|]/g, '_')
    .replace(/\s+/g, ' ')
    .replace(/[. ]+$/g, '')
    .trim()
  const clipped = Array.from(cleaned).slice(0, 80).join('').trim()
  return clipped || fallback
}

function selectedFileName(feature, ext) {
  const properties = feature.properties
  const name = safeFilenamePart(properties.name || properties.code, '区划')
  const year = safeFilenamePart(yearText.value, '年份')
  const code = safeFilenamePart(properties.code ?? properties.featureId, '代码')
  return `CTAmap_${name}_${year}_${code}.${ext}`
}

function saveBlob(blob, filename) {
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = filename
  document.body.appendChild(link)
  link.click()
  link.remove()
  setTimeout(() => URL.revokeObjectURL(url), 1500)
}

async function loadSelectedFeature() {
  if (selectedFeature.value && String(selectedFeature.value.properties.featureId) === selectedId.value && validYear.value && validRegion.value) return
  const id = ++requestId
  const selected = selectedId.value
  const currentController = new AbortController()
  controller = currentController
  loadingFeature.value = true
  activeFormat.value = ''
  selectedFeature.value = null
  message.value = '正在加载所选区划…'
  const params = new URLSearchParams({ year: yearText.value, level: props.level, province: provinceText.value })
  try {
    const response = await fetch(`/api/features?${params}`, { signal: currentController.signal, headers: { Accept: 'application/geo+json, application/json' } })
    if (!response.ok) throw new Error(`获取区划失败（HTTP ${response.status}），请稍后重试。`)
    const data = await response.json()
    if (!data || data.type !== 'FeatureCollection' || !Array.isArray(data.features)) throw new Error('返回的数据不是有效的区划集合，请稍后重试。')
    if (id !== requestId) return
    const matches = data.features.filter(feature => (
      feature && feature.properties && typeof feature.properties === 'object' && !Array.isArray(feature.properties) &&
      String(feature.properties.featureId) === selected
    ))
    if (matches.length > 1) throw new Error('所选区划的标识不唯一，无法安全下载。')
    if (!matches.length) throw new Error('当前范围中没有找到所选的区划对象，请重新选择。')
    const feature = cleanFeature(matches[0])
    if (String(feature.properties.featureId) !== selected) throw new Error('所选区划的标识校验失败，请重新选择。')
    if (id !== requestId) return
    selectedFeature.value = feature
    message.value = ''
  } catch (error) {
    if (id === requestId && error.name !== 'AbortError') {
      selectedFeature.value = null
      message.value = error instanceof SyntaxError ? '服务器返回的数据无法解析，请稍后重试。' : (error.message || '加载所选区划失败，请检查网络后重试。')
    }
  } finally {
    if (id === requestId) { controller = null; loadingFeature.value = false }
  }
}

async function exportSelected(key) {
  if (busy.value || loadingFeature.value) return
  message.value = ''
  if (!validYear.value) { message.value = '请选择 1949—2026 年的有效年份。'; return }
  if (!validRegion.value) { message.value = '请选择有效的区划层级和省份范围。'; return }
  const selected = selectedId.value
  const feature = selectedFeature.value
  if (!selected || !feature) { message.value = '当前范围中没有找到所选的区划对象，请重新选择。'; return }
  if (String(feature.properties.featureId) !== selected) {
    selectedFeature.value = null
    message.value = '所选区划的标识校验失败，请重新选择。'
    return
  }
  const item = downloadFormats.find(format => format.key === key)
  if (!item) return
  const id = ++requestId
  busy.value = true
  activeFormat.value = key
  try {
    let blob
    if (!feature.geometry && !['geojson', 'csv'].includes(key)) throw new Error('该区划没有边界几何，无法导出此格式。')
    if (key === 'geojson') {
      blob = new Blob([JSON.stringify({ type: 'FeatureCollection', features: [feature] })], { type: 'application/geo+json;charset=utf-8' })
    } else if (key === 'csv') {
      const content = '\ufeff' + [fields.map(csvCell).join(','), fields.map(field => csvCell(feature.properties[field])).join(',')].join('\r\n') + '\r\n'
      blob = new Blob([content], { type: 'text/csv;charset=utf-8' })
    } else if (key === 'jpg' || key === 'svg') {
      blob = await imageBlob(feature, key)
    } else if (key === 'kml') {
      blob = await kmlBlob(feature)
    } else if (key === 'shp') {
      blob = await shpBlob(feature)
    }
    if (id !== requestId) return
    if (!(blob instanceof Blob)) throw new Error('生成的导出文件格式不正确，请稍后重试。')
    if (selectedId.value !== selected || String(feature.properties.featureId) !== selected) {
      message.value = '地图范围已变化，请重新选择后下载。'
      return
    }
    const filename = selectedFileName(feature, item.ext)
    saveBlob(blob, filename)
    message.value = `已生成 ${filename}。`
  } catch (error) {
    if (id === requestId && error.name !== 'AbortError') message.value = error.message || '生成文件失败，请稍后重试。'
  } finally {
    if (id === requestId) { busy.value = false; activeFormat.value = ''; controller = null }
  }
}

async function exportRegion() {
  if (busy.value) return
  message.value = ''
  if (!validYear.value) { message.value = '请选择 1949—2026 年的有效年份。'; return }
  if (!validRegion.value) { message.value = '请选择有效的区划层级和省份范围。'; return }
  if (scope.value === 'selected' && !selectedId.value) { message.value = '请先在地图上选中一个区划。'; return }
  const id = ++requestId
  const currentController = new AbortController()
  controller = currentController
  busy.value = true
  const params = new URLSearchParams({ year: yearText.value, level: props.level, province: provinceText.value })
  const selected = selectedId.value
  const chosenScope = scope.value
  const chosenFormat = format.value
  try {
    const response = await fetch(`/api/features?${params}`, { signal: currentController.signal, headers: { Accept: 'application/geo+json, application/json' } })
    if (!response.ok) throw new Error(`获取区划失败（HTTP ${response.status}），请稍后重试。`)
    const data = await response.json()
    if (!data || data.type !== 'FeatureCollection' || !Array.isArray(data.features)) throw new Error('返回的数据不是有效的区划集合，请稍后重试。')
    let rawFeatures = data.features
    if (chosenScope === 'selected') {
      rawFeatures = rawFeatures.filter(feature => feature && feature.properties && typeof feature.properties === 'object' && !Array.isArray(feature.properties) && String(feature.properties.featureId) === selected)
      if (rawFeatures.length > 1) throw new Error('选中区划的标识不唯一，无法安全导出。')
    }
    if (!rawFeatures.length) throw new Error(chosenScope === 'selected' ? '当前范围中没有找到选中的区划，请重新选择。' : '当前范围没有可导出的区划数据。')
    const features = rawFeatures.map(cleanFeature)
    if (id !== requestId) return
    const content = chosenFormat === 'csv'
      ? '\ufeff' + [fields.map(csvCell).join(','), ...features.map(feature => fields.map(field => csvCell(feature.properties[field])).join(','))].join('\r\n') + '\r\n'
      : JSON.stringify({ type: 'FeatureCollection', features })
    const blob = new Blob([content], { type: chosenFormat === 'csv' ? 'text/csv;charset=utf-8' : 'application/geo+json;charset=utf-8' })
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = `CTAmap_${yearText.value}_${props.level}_${provinceText.value}_${chosenScope}.${chosenFormat === 'csv' ? 'csv' : 'geojson'}`
    document.body.appendChild(link)
    link.click()
    link.remove()
    setTimeout(() => URL.revokeObjectURL(url), 1000)
    message.value = `已生成 ${features.length} 个区划的展示数据。`
  } catch (error) {
    if (id === requestId && error.name !== 'AbortError') message.value = error instanceof SyntaxError ? '服务器返回的数据无法解析，请稍后重试。' : (error.message || '导出失败，请检查网络后重试。')
  } finally {
    if (id === requestId) { controller = null; busy.value = false }
  }
}

watch(() => [props.year, props.level, props.province, props.featureId, props.selectedOnly], () => {
  cancelRequest()
  selectedFeature.value = null
  if (!selectedId.value) scope.value = 'region'
  if (!open.value) return
  if (!props.selectedOnly) {
    message.value = '地图范围已变化，请确认后导出。'
    return
  }
  message.value = ''
  if (!validYear.value) { message.value = '请选择 1949—2026 年的有效年份。'; return }
  if (!validRegion.value) { message.value = '请选择有效的区划层级和省份范围。'; return }
  if (!selectedId.value) { message.value = '请先在地图上选中一个区划。'; return }
  loadSelectedFeature()
})
onBeforeUnmount(() => {
  cancelRequest()
  selectedFeature.value = null
})
</script>

<template>
  <button ref="trigger" type="button" class="re-trigger" @click="show">{{ selectedOnly ? '下载' : '导出当前范围' }}</button>
  <Teleport to="body">
    <div v-if="open" class="re-overlay" @click.self="close">
      <section ref="dialog" class="re-dialog" role="dialog" aria-modal="true" aria-labelledby="re-title" tabindex="-1" @keydown="onKeydown">
        <div class="re-heading">
          <div><p class="re-eyebrow">{{ eyebrowText }}</p><h2 id="re-title">{{ titleText }}</h2></div>
          <button type="button" class="re-close" aria-label="关闭导出窗口" @click="close">×</button>
        </div>
        <p v-if="selectedOnly" class="re-context">{{ yearText || '未选年份' }} · {{ levels[level] || '未选层级' }} · {{ selectedLabel || '所选区划' }}</p>
        <p v-else class="re-context">{{ yearText || '未选年份' }} · {{ levels[level] || '未选层级' }} · {{ provinceText === 'all' ? '全国' : (provinceText || '未选省份') }}</p>
        <p class="re-note">以下导出使用地图展示用的简化边界和公开属性，不适合精确空间分析。</p>
        <template v-if="selectedOnly">
          <div class="re-downloads" role="group" aria-label="一键下载所选区划">
            <button
              v-for="item in downloadFormats"
              :key="item.key"
              type="button"
              class="re-primary re-format-btn"
              :data-format="item.key"
              :disabled="loadingFeature || busy || !canDownloadSelected"
              @click="exportSelected(item.key)"
            >{{ activeFormat === item.key ? '正在生成…' : item.label }}</button>
          </div>
          <p v-if="message" class="re-status" role="status" aria-live="polite">{{ message }}</p>
        </template>
        <template v-else>
          <fieldset>
            <legend>导出范围</legend>
            <label><input v-model="scope" type="radio" value="region" name="re-scope"> {{ scopeLabel }}</label>
            <label><input v-model="scope" type="radio" value="selected" name="re-scope" :disabled="!selectedId"> 选中一个区划<span v-if="!selectedId" class="re-muted">（请先在地图上选择）</span></label>
          </fieldset>
          <fieldset>
            <legend>文件格式</legend>
            <label><input v-model="format" type="radio" value="geojson" name="re-format"> GeoJSON（含简化边界）</label>
            <label><input v-model="format" type="radio" value="csv" name="re-format"> 属性 CSV（UTF-8 BOM）</label>
          </fieldset>
          <p v-if="!validRegion" class="re-hint">选择“全国”可导出全国范围数据。</p>
          <p v-if="message" class="re-status" role="status" aria-live="polite">{{ message }}</p>
          <button type="button" class="re-primary" :disabled="busy || !validYear || !validRegion || (scope === 'selected' && !selectedId)" @click="exportRegion">{{ busy ? '正在生成…' : '下载展示数据' }}</button>
          <div class="re-original">
            <strong>需要全年数据？</strong>
            <p>年度 GeoPackage 包含该年省、地、县三级数据，不受当前范围或选中区划限制；具体内容以数据服务提供的版本为准。</p>
            <a v-if="validYear" :href="downloadUrl" class="re-link">下载 {{ yearText }} 年 GeoPackage</a>
            <span v-else class="re-muted">请选择有效年份后下载。</span>
          </div>
        </template>
      </section>
    </div>
  </Teleport>
</template>

<style scoped>
.re-trigger,.re-primary{border:1px solid #1c716d;border-radius:var(--radius-control);background:#1c716d;color:#fff;font:inherit;font-size:.875rem;font-weight:600;cursor:pointer;padding:.48rem .8rem;line-height:1.3}
.re-trigger:hover,.re-primary:hover:not(:disabled){background:#155d59}
.re-primary:disabled{opacity:.5;cursor:not-allowed}
.re-overlay{position:fixed;inset:0;z-index:10000;display:flex;align-items:center;justify-content:center;padding:16px;background:rgba(15,35,48,.52)}
.re-dialog{box-sizing:border-box;width:min(100%,480px);max-height:calc(100dvh - 32px);overflow:auto;padding:24px;border:1px solid #d9e3df;border-radius:var(--radius-dialog);background:#fbfaf5;color:#203b49;box-shadow:0 18px 55px rgba(15,35,48,.25);font-family:var(--font-sans)}
.re-heading{display:flex;justify-content:space-between;gap:16px;align-items:flex-start}
.re-heading>div{min-width:0}
.re-heading h2{margin:3px 0 0;font-family:var(--font-serif);font-size:1.3rem;overflow-wrap:anywhere}
.re-eyebrow{margin:0;color:#43827b;font-size:.72rem;font-weight:700;letter-spacing:.08em}
.re-close{border:0;border-radius:var(--radius-control);background:transparent;color:#435c65;font-size:1.6rem;line-height:1;cursor:pointer}
.re-context{font-size:.85rem;font-weight:600;margin:16px 0 8px;overflow-wrap:anywhere}
.re-note,.re-hint,.re-status{font-size:.84rem;line-height:1.6}
.re-note{color:#536a70;margin:0 0 15px}
.re-hint,.re-status{color:#235c59;margin:10px 0;overflow-wrap:anywhere}
fieldset{min-width:0;border:0;border-top:1px solid #e0e9e4;margin:0;padding:13px 0}
legend{padding:0 8px 0 0;font-weight:700;font-size:.88rem}
label{display:block;margin:8px 0;font-size:.88rem;cursor:pointer;overflow-wrap:anywhere}
input{accent-color:#1c716d;vertical-align:middle;margin-right:5px}
.re-muted{color:#75858a;font-size:.82rem}
.re-original{border-top:1px solid #dce6e1;margin-top:20px;padding-top:16px;font-size:.85rem}
.re-original p{color:#536a70;line-height:1.6;margin:6px 0 10px;overflow-wrap:anywhere}
.re-link{color:#176b66;font-weight:700;text-underline-offset:3px}
.re-downloads{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;margin-top:16px}
.re-format-btn{box-sizing:border-box;width:100%;min-height:44px;cursor:pointer}
.re-trigger:focus-visible,.re-dialog :is(button,input,a):focus-visible{outline:2px solid var(--teal);outline-offset:2px}
@media(max-width:480px){.re-overlay{align-items:flex-end;padding:8px}.re-dialog{max-height:calc(100dvh - 16px);padding:20px;border-radius:var(--radius-dialog)}.re-downloads{grid-template-columns:1fr}}
</style>
