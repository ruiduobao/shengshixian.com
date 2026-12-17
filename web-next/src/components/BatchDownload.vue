<script setup>
import { ref, computed, nextTick, onBeforeUnmount, watch } from 'vue'

const props = defineProps({ year: { type: [Number, String], default: null }, format: { type: String, default: 'gpkg' } })
const supportedFormats = ['gpkg', 'shp', 'kml', 'geojson']
const activeFormat = ref('gpkg')
const requestedFormat = computed(() => props.format.toLowerCase())
const visible = ref(false)
const dialog = ref(null)
const trigger = ref(null)
const indexedFiles = ref([])
const files = computed(() => indexedFiles.value.map(file => ({
  ...file,
  format: activeFormat.value,
  bytes: activeFormat.value === 'gpkg' ? file.bytes : null,
  version: activeFormat.value === 'gpkg' ? file.version : null,
  url: `/api/download?year=${file.year}&format=${activeFormat.value}`
})))
const formatError = computed(() => supportedFormats.includes(activeFormat.value) ? '' : `不支持的下载格式：${activeFormat.value}`)
const selected = ref([])
const loading = ref(false)
const error = ref('')
const notice = ref('')
const rangeStart = ref('')
const rangeEnd = ref('')
const working = ref(false)
const currentYear = ref(null)
const transferred = ref(0)
const progressTotal = ref(0)
const results = ref([])
const supportsDirectory = typeof window !== 'undefined' && typeof window.showDirectoryPicker === 'function' && window.isSecureContext
let controller = null
let previousFocus = null
let requestId = 0
let unmounted = false

const chosen = computed(() => files.value.filter(file => selected.value.includes(file.year)))
const totalBytes = computed(() => chosen.value.some(file => file.bytes === null) ? null : chosen.value.reduce((sum, file) => sum + file.bytes, 0))
watch([requestedFormat, working], ([format, busy]) => {
  if (!busy) {
    if (activeFormat.value !== format) { notice.value = ''; results.value = [] }
    activeFormat.value = format
  }
}, { immediate: true, flush: 'sync' })
const percent = computed(() => progressTotal.value ? Math.min(100, Math.round(transferred.value / progressTotal.value * 100)) : 0)
const allPublicSimplified = computed(() => files.value.length > 0 && files.value.every(file => file.version === 'public-simplified'))

function versionLabel(version) {
  return version === 'public-simplified' ? '公开简化版' : (version ?? '未知')
}
const listText = computed(() => chosen.value.map(file => {
  return `${file.year}\t${file.format.toUpperCase()}\t${file.bytes === null ? '未知' : `${file.bytes} bytes`}\t${versionLabel(file.version)}\t${location.origin}${file.url}`
}).join('\n'))

function size(bytes) {
  if (bytes === null) return '未知'
  if (bytes === 0) return '0 B'
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB']
  const index = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), units.length - 1)
  return `${(bytes / 1024 ** index).toFixed(index ? 2 : 0)} ${units[index]}`
}

function normalize(raw) {
  const year = String(raw?.year ?? '')
  if (!/^\d{4}$/.test(year) || !Number.isSafeInteger(raw?.bytes) || raw.bytes < 0 || typeof raw.version !== 'string' || !raw.version.trim() || typeof raw.url !== 'string') return null
  try {
    const url = new URL(raw.url, location.origin)
    if (url.origin !== location.origin || url.username || url.password || url.pathname !== '/api/download' || url.hash || url.searchParams.size !== 1 || url.searchParams.get('year') !== year) return null
    return { year, bytes: raw.bytes, version: raw.version, url: `/api/download?year=${year}` }
  } catch { return null }
}

async function loadFiles() {
  const id = ++requestId
  loading.value = true
  error.value = ''
  try {
    const response = await fetch('/api/files', { cache: 'no-store', redirect: 'error' })
    if (!response.ok) throw new Error(`HTTP ${response.status}`)
    const data = await response.json()
    if (!Array.isArray(data.files)) throw new Error('清单格式不正确')
    const mapped = data.files.map(normalize)
    if (mapped.some(file => !file) || new Set(mapped.map(file => file.year)).size !== mapped.length) throw new Error('清单包含无效或重复的文件信息')
    if (id !== requestId) return
    indexedFiles.value = mapped.sort((a, b) => Number(a.year) - Number(b.year))
    selected.value = files.value.some(file => file.year === String(props.year)) ? [String(props.year)] : []
    rangeStart.value = files.value[0]?.year ?? ''
    rangeEnd.value = files.value.at(-1)?.year ?? ''
  } catch (err) {
    if (id === requestId) error.value = `无法读取文件清单：${err.message}`
  } finally {
    if (id === requestId) loading.value = false
  }
}

function show() {
  previousFocus = document.activeElement
  visible.value = true
  notice.value = ''
  results.value = []
  loadFiles()
  nextTick(() => dialog.value?.focus())
}
function close() {
  if (working.value) return
  visible.value = false
  requestId++
  nextTick(() => (previousFocus?.isConnected ? previousFocus : trigger.value)?.focus())
}
function keydown(event) {
  if (event.key === 'Escape') { event.preventDefault(); close(); return }
  if (event.key !== 'Tab') return
  const nodes = [...dialog.value.querySelectorAll('button:not([disabled]), input:not([disabled]), select:not([disabled]), a[href]')].filter(el => el.getClientRects().length)
  if (!nodes.length) { event.preventDefault(); dialog.value.focus(); return }
  if (event.shiftKey && (document.activeElement === nodes[0] || document.activeElement === dialog.value)) { event.preventDefault(); nodes.at(-1).focus() }
  else if (!event.shiftKey && document.activeElement === nodes.at(-1)) { event.preventDefault(); nodes[0].focus() }
}
function addRange() {
  const low = Math.min(Number(rangeStart.value), Number(rangeEnd.value))
  const high = Math.max(Number(rangeStart.value), Number(rangeEnd.value))
  selected.value = [...new Set([...selected.value, ...files.value.filter(file => Number(file.year) >= low && Number(file.year) <= high).map(file => file.year)])]
}
async function copyList() {
  try {
    if (!navigator.clipboard?.writeText) throw new Error('clipboard unavailable')
    await navigator.clipboard.writeText(listText.value)
    notice.value = '下载列表已复制。'
  } catch { notice.value = '无法复制，请使用“导出列表”保存。' }
}
function exportList() {
  const blob = new Blob(['年份\t格式\t字节数\t版本\t链接\n', listText.value, '\n'], { type: 'text/plain;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = 'CTAmap_下载列表.txt'
  link.click()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}
function filename(file) {
  if (file.format !== 'gpkg') return `CTAmap_${file.year}_${file.format.toUpperCase()}.zip`
  const version = file.version.replace(/[^a-zA-Z0-9._-]/g, '_').slice(0, 100)
  return `CTAmap_${file.year}_${version}.gpkg`
}
async function startDownload() {
  if (!chosen.value.length || working.value || !supportsDirectory || formatError.value) return
  const queue = chosen.value.map(file => ({ ...file }))
  working.value = true
  // The directory picker must be invoked directly in the user's click gesture.
  let directory
  try { directory = await window.showDirectoryPicker({ mode: 'readwrite' }) }
  catch (err) {
    if (err.name !== 'AbortError') notice.value = `无法选择目录：${err.message}`
    working.value = false
    return
  }
  if (unmounted) { working.value = false; return }
  results.value = []
  notice.value = ''
  controller = new AbortController()
  const signal = controller.signal
  try {
    for (const file of queue) {
      if (signal.aborted) break
      currentYear.value = file.year
      transferred.value = 0
      progressTotal.value = file.bytes
      let writable
      try {
        const name = filename(file)
        try {
          await directory.getFileHandle(name)
          throw new Error('目标文件已存在，已跳过以避免覆盖')
        } catch (err) { if (err.name !== 'NotFoundError') throw err }
        if (signal.aborted) throw new DOMException('已取消', 'AbortError')
        const response = await fetch(file.url, { signal, cache: 'no-store', redirect: 'error' })
        if (!response.ok) throw new Error(`下载请求失败（HTTP ${response.status}）`)
        const version = response.headers.get('X-CTAmap-Version')
        if (file.version !== null && version && version !== file.version) throw new Error('文件版本已变化，请重新读取清单')
        const length = response.headers.get('Content-Length')
        if (length !== null && (!/^\d+$/.test(length) || !Number.isSafeInteger(Number(length)))) throw new Error('响应大小无效')
        const expectedBytes = file.bytes ?? (length === null ? null : Number(length))
        if (file.bytes !== null && length !== null && Number(length) !== file.bytes) throw new Error('响应大小与清单不一致，请重新读取清单')
        progressTotal.value = expectedBytes ?? 0
        if (!response.body) throw new Error('浏览器不支持流式读取')
        if (signal.aborted) throw new DOMException('已取消', 'AbortError')
        const handle = await directory.getFileHandle(name, { create: true })
        // Recheck the newly obtained handle before opening a writable stream.
        if ((await handle.getFile()).size !== 0) throw new Error('目标文件已存在，已跳过以避免覆盖')
        writable = await handle.createWritable({ mode: 'exclusive' })
        const reader = response.body.getReader()
        try {
          while (true) {
            if (signal.aborted) throw new DOMException('已取消', 'AbortError')
            const { done, value } = await reader.read()
            if (done) break
            transferred.value += value.byteLength
            if (expectedBytes !== null && transferred.value > expectedBytes) throw new Error('接收大小超过预期')
            await writable.write(value)
          }
        } finally { reader.releaseLock() }
        if (signal.aborted) throw new DOMException('已取消', 'AbortError')
        if (expectedBytes !== null && transferred.value !== expectedBytes) throw new Error(`大小不匹配：收到 ${size(transferred.value)}，预期 ${size(expectedBytes)}`)
        await writable.close()
        writable = null
        results.value.push({ year: file.year, message: '已完成', ok: true })
      } catch (err) {
        if (writable) { try { await writable.abort() } catch {} }
        results.value.push({ year: file.year, message: signal.aborted || err.name === 'AbortError' ? '已取消' : (err.message || '下载失败'), ok: false })
        if (signal.aborted || err.name === 'AbortError') break
      }
    }
    notice.value = signal.aborted ? '已取消后续下载。' : '下载任务结束，请查看各年份结果。'
  } finally {
    working.value = false
    currentYear.value = null
    controller = null
  }
}
function cancelDownload() { controller?.abort(); notice.value = '正在取消…' }
onBeforeUnmount(() => { unmounted = true; requestId++; controller?.abort() })
</script>

<template>
  <button ref="trigger" class="batch-trigger" type="button" @click="show"><span aria-hidden="true">↓</span> 批量下载</button>
  <Teleport to="body">
    <div v-if="visible" class="batch-overlay" @click.self="close">
      <section ref="dialog" class="batch-dialog" role="dialog" aria-modal="true" aria-labelledby="batch-title" tabindex="-1" @keydown="keydown">
        <header class="batch-header">
          <div><span class="batch-eyebrow">CTAMAP · DOWNLOAD</span><h2 id="batch-title">批量下载</h2><p>选择年份，复制列表或直接下载。</p></div>
          <button class="batch-close" type="button" aria-label="关闭" :disabled="working" @click="close">×</button>
        </header>
        <div class="batch-body">
          <p v-if="allPublicSimplified" class="batch-version-note" role="note">当前为公开简化版，适合浏览与一般制图，不是原始高精度包。</p>
          <p v-if="formatError" class="batch-state" role="alert">{{ formatError }}</p>
          <p v-else-if="loading" class="batch-state" role="status">正在读取文件清单…</p>
          <div v-else-if="error" class="batch-state" role="alert">{{ error }} <button class="batch-text-button" type="button" @click="loadFiles">重试</button></div>
          <p v-else-if="!files.length" class="batch-state">当前没有可下载的年度文件。</p>
          <template v-else>
            <p v-if="activeFormat !== 'gpkg'" class="batch-hint">年份来自 GPKG 清单；所选格式的可用性和大小以下载响应为准。</p>
            <div class="batch-controls">
              <div class="batch-range"><label>从 <select v-model="rangeStart" :disabled="working"><option v-for="file in files" :key="file.year" :value="file.year">{{ file.year }}</option></select></label><label>至 <select v-model="rangeEnd" :disabled="working"><option v-for="file in files" :key="file.year" :value="file.year">{{ file.year }}</option></select></label><button type="button" :disabled="working" @click="addRange">添加区间</button></div>
              <button class="batch-text-button" type="button" :disabled="working || !selected.length" @click="selected = []">清空选择</button>
            </div>
            <div class="batch-years" aria-label="选择下载年份"><label v-for="file in files" :key="file.year" class="batch-year" :class="{ active: selected.includes(file.year) }" :title="versionLabel(file.version)"><input v-model="selected" type="checkbox" :value="file.year" :disabled="working" :aria-label="`${file.year} 年`"><span>{{ file.year }}</span></label></div>
            <div class="batch-summary"><strong>已选 {{ chosen.length }} 年 · {{ activeFormat.toUpperCase() }}</strong><span>合计 {{ size(totalBytes) }}</span></div>
            <div v-if="chosen.length" class="batch-list" aria-label="已选文件信息">
              <div v-for="file in chosen" :key="file.year" class="batch-file"><div><strong>{{ file.year }}</strong><span>{{ file.format.toUpperCase() }} · {{ size(file.bytes) }}<template v-if="file.bytes !== null"> · {{ file.bytes.toLocaleString() }} 字节</template> · {{ versionLabel(file.version) }}</span></div><a v-if="!working" :href="file.url" :download="filename(file)">下载链接 ↗</a><small>{{ file.url }}</small></div>
            </div>
            <div class="batch-actions"><button type="button" :disabled="!chosen.length || working" @click="copyList">复制列表</button><button type="button" :disabled="!chosen.length || working" @click="exportList">导出列表</button><button v-if="supportsDirectory" class="batch-primary" type="button" :disabled="!chosen.length || working" @click="startDownload">选择目录并逐年下载</button><button v-if="working" class="batch-cancel" type="button" @click="cancelDownload">取消下载</button></div>
            <p class="batch-hint">{{ supportsDirectory ? '选择目录后开始下载；同名文件跳过，请保持页面打开。' : '当前浏览器不支持选择目录写入，请使用上方直接下载链接。' }}</p>
            <div v-if="working" class="batch-progress" role="status"><div><strong>正在下载 {{ currentYear }} 年</strong><span>{{ size(transferred) }} / {{ progressTotal ? size(progressTotal) : '未知' }}</span></div><progress :value="progressTotal ? transferred : null" :max="progressTotal || 1" :aria-label="`${currentYear} 年下载进度`"></progress><small v-if="progressTotal">{{ percent }}%</small></div>
            <p v-if="notice" class="batch-notice" role="status">{{ notice }}</p>
            <ul v-if="results.length" class="batch-results"><li v-for="result in results" :key="result.year" :class="{ failed: !result.ok }">{{ result.year }} 年：{{ result.message }}</li></ul>
          </template>
        </div>
      </section>
    </div>
  </Teleport>
</template>

<style scoped>
.batch-trigger,.batch-dialog button,.batch-dialog select { font: inherit; }
.batch-trigger { border: 1px solid #087f78; border-radius: 10px; padding: .72rem 1.05rem; background: #087f78; color: white; font-weight: 700; cursor: pointer; }
.batch-trigger span { margin-right: .35rem; font-size: 1.1em; }
.batch-overlay { position: fixed; inset: 0; z-index: 9999; display: grid; place-items: center; padding: 20px; background: rgba(12,31,42,.57); }
.batch-dialog { box-sizing: border-box; width: min(780px, 100%); max-height: min(90vh, 900px); display: flex; flex-direction: column; overflow: hidden; background: #faf9f5; color: #142f40; border-radius: 20px; box-shadow: 0 24px 80px #0c1f2a55; font-family: system-ui, sans-serif; }
.batch-dialog *, .batch-dialog *::before, .batch-dialog *::after { box-sizing: border-box; }
.batch-header { display: flex; justify-content: space-between; gap: 1rem; padding: 28px 30px 20px; border-bottom: 1px solid #dce5df; }
.batch-eyebrow { color: #087f78; font-size: .69rem; letter-spacing: .16em; font-weight: 800; }
.batch-header h2 { margin: .45rem 0 .35rem; font-size: 1.5rem; line-height: 1.3; }
.batch-header p, .batch-hint { margin: 0; color: #62777b; font-size: .86rem; line-height: 1.6; }
.batch-close { border: 0; background: transparent; color: #536e73; font-size: 1.8rem !important; line-height: 1; cursor: pointer; align-self: flex-start; }
.batch-body { overflow-y: auto; padding: 22px 30px 30px; }
.batch-state { padding: 1rem 0; color: #536e73; }
.batch-version-note { margin: 0 0 14px; padding: 10px 12px; border-left: 3px solid #087f78; background: #eaf4f1; color: #264b50; font-size: .84rem; line-height: 1.65; }
.batch-controls,.batch-range,.batch-summary,.batch-actions { display: flex; align-items: center; gap: .65rem; flex-wrap: wrap; }
.batch-controls { justify-content: space-between; margin-bottom: 16px; }
.batch-range label { display: flex; align-items: center; gap: .4rem; color: #536e73; font-size: .85rem; }
.batch-dialog select,.batch-dialog button:not(.batch-close) { border: 1px solid #cbdcd7; border-radius: 8px; background: white; color: #142f40; padding: .5rem .7rem; cursor: pointer; }
.batch-dialog button:disabled { opacity: .48; cursor: not-allowed; }
.batch-dialog button:focus-visible,.batch-dialog select:focus-visible,.batch-dialog input:focus-visible,.batch-dialog a:focus-visible { outline: 3px solid #36a49b; outline-offset: 2px; }
.batch-dialog .batch-text-button { border: 0 !important; background: transparent !important; color: #087f78 !important; }
.batch-years { display: grid; grid-template-columns: repeat(auto-fill,minmax(76px,1fr)); gap: 8px; max-height: 200px; overflow: auto; padding: 2px; }
.batch-year { display: flex; align-items: center; justify-content: center; gap: .3rem; border: 1px solid #d9e3de; border-radius: 8px; padding: .55rem .3rem; background: #fff; cursor: pointer; font-size: .85rem; }
.batch-year.active { background: #e6f3ef; border-color: #087f78; color: #076c67; font-weight: 700; }
.batch-year input { accent-color: #087f78; margin: 0; }
.batch-summary { justify-content: space-between; margin: 22px 0 10px; color: #087f78; font-size: .9rem; }
.batch-list { max-height: 240px; overflow: auto; border: 1px solid #dce5df; border-radius: 10px; background: #fff; }
.batch-file { display: grid; grid-template-columns: 1fr auto; gap: 4px 12px; padding: 11px 13px; border-bottom: 1px solid #edf1ee; font-size: .85rem; }
.batch-file:last-child { border: 0; }.batch-file strong { margin-right: .65rem; }.batch-file span,.batch-file small { color: #62777b; overflow-wrap: anywhere; }.batch-file a { color: #087f78; font-weight: 700; }.batch-file small { grid-column: 1 / -1; }
.batch-actions { margin-top: 18px; }.batch-dialog .batch-primary { background: #087f78 !important; border-color: #087f78 !important; color: white !important; font-weight: 700; }.batch-dialog .batch-cancel { color: #9a4132 !important; }
.batch-hint { margin-top: 10px; }.batch-progress { margin-top: 16px; }.batch-progress div { display: flex; justify-content: space-between; gap: 10px; font-size: .85rem; }.batch-progress progress { width: 100%; height: 10px; accent-color: #087f78; }.batch-progress small { color: #62777b; }.batch-notice { color: #087f78; font-size: .85rem; }.batch-results { margin: 10px 0 0; padding-left: 1.2rem; font-size: .85rem; line-height: 1.7; }.batch-results .failed { color: #a34332; }
@media (max-width: 560px) { .batch-overlay { padding: 10px; }.batch-dialog { max-height: 94vh; border-radius: 14px; }.batch-header { padding: 22px 18px 16px; }.batch-body { padding: 18px; }.batch-header h2 { font-size: 1.25rem; }.batch-file { grid-template-columns: 1fr; }.batch-file small { grid-column: auto; }.batch-actions button { flex: 1 1 auto; } }
</style>
