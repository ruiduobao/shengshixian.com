<script setup>
import { ref, computed, nextTick, onBeforeUnmount, watch } from 'vue'

const props = defineProps({ year: { type: [Number, String], default: null }, format: { type: String, default: 'gpkg' }, files: { type: Array, default: () => [] }, calculateSize: { type: Function, required: true } })
const emit = defineEmits(['select-year', 'retry-size', 'refresh-files'])
const supportedFormats = ['gpkg', 'shp', 'kml', 'geojson']
const activeFormat = ref('gpkg')
const PUBLIC_VERSION_LABEL = 'CTAmap 团队修订公开版（1949–2026）'
const requestedFormat = computed(() => props.format.toLowerCase())
const visible = ref(false)
const dialog = ref(null)
const trigger = ref(null)
const cancelButton = ref(null)
const downloadButton = ref(null)
const SHA256_RE = /^[0-9a-f]{64}$/
const files = computed(() => props.files.map(file => {
  const format = activeFormat.value
  const bytes = format === 'gpkg' ? file.bytes : file.formats?.[format]?.size ?? null
  const trustedNative = file.layer
    ? (file.precision === 'native'
      && SHA256_RE.test(file.sourceSha256 || '')
      && typeof file.materialVersion === 'string' && file.materialVersion.length > 0
      && (file.layer !== 'maritime'
        || (file.shared === true && file.historicalUse === false
          && file.temporal === 'shared-modern-reference')))
    : (file.precision === 'native')
  const layerFormatReady = !file.layer || (format === 'gpkg'
    ? file.bytes !== null && SHA256_RE.test(file.sha256 || '')
    : file.formats?.[format]?.size != null && SHA256_RE.test(file.formats?.[format]?.sha256 || ''))
  const metaReady = trustedNative && layerFormatReady
  return {
    ...file,
    year: String(file.year),
    format,
    bytes,
    version: file.version === '未标明' ? null : file.version,
    trustedNative,
    metaReady,
    linkBlockReason: metaReady ? '' : (!trustedNative ? 'untrusted' : 'format'),
    // Layer rows keep their own layer in every batch URL; legacy rows (no
    // layer) keep the exact `year&format` URL.
    url: `/api/download?year=${file.year}&format=${format}${file.layer ? `&layer=${file.layer}` : ''}`
  }
}))
const formatError = computed(() => supportedFormats.includes(activeFormat.value) ? '' : `不支持的下载格式：${activeFormat.value}`)
const selected = ref([])
const notice = ref('')
const rangeStart = ref('')
const rangeEnd = ref('')
const working = ref(false)
const calculating = ref(false)
const calculatingYear = ref(null)
let calculationId = 0
const currentYear = ref(null)
const transferred = ref(0)
const progressTotal = ref(0)
const results = ref([])
const supportsDirectory = typeof window !== 'undefined' && typeof window.showDirectoryPicker === 'function' && window.isSecureContext && typeof globalThis.crypto?.randomUUID === 'function'
const batchDirectory = ref('')
const retryQueue = ref([])
let controller = null
let previousFocus = null
let unmounted = false

const chosen = computed(() => files.value.filter(file => selected.value.includes(file.year)))
const totalBytes = computed(() => chosen.value.some(file => file.bytes === null) ? null : chosen.value.reduce((sum, file) => sum + file.bytes, 0))
// Layer rows only link/download when their own format metadata exists; legacy
// rows keep the existing calculate-size behavior.
const hasLayerRows = computed(() => files.value.some(file => file.layer))
const allChosenReady = computed(() => chosen.value.every(file => file.metaReady))
watch([requestedFormat, working], ([format, busy]) => {
  if (!busy) {
    if (activeFormat.value !== format) { notice.value = ''; results.value = []; retryQueue.value = []; batchDirectory.value = '' }
    activeFormat.value = format
  }
}, { immediate: true, flush: 'sync' })
watch(working, async (busy) => {
  await nextTick()
  if (!visible.value) return
  if (busy) cancelButton.value?.focus()
  else if (document.activeElement === document.body || !document.activeElement?.isConnected) {
    ;(downloadButton.value || dialog.value)?.focus()
  }
})
const percent = computed(() => progressTotal.value ? Math.min(100, Math.round(transferred.value / progressTotal.value * 100)) : 0)
const allNative = computed(() => files.value.length > 0 && files.value.every(file => file.precision === 'native'))

function batchVersionLabel(file) {
  const version = typeof file === 'string' ? file : (file && file.version)
  if (!version) return '未标明'
  if (file && typeof file === 'object') {
    const source = typeof file.source === 'string' ? file.source.trim() : ''
    const rawProvenance = typeof file.sourceVersion === 'string' && file.sourceVersion.trim()
      ? file.sourceVersion.trim()
      : (typeof version === 'string' ? version : '')
    const provenance = rawProvenance.replace(/-corrected$/i, '')
    const corrected = file.corrected === true || /-corrected$/i.test(source) || /-corrected$/i.test(rawProvenance)
    const base = corrected
      ? `${PUBLIC_VERSION_LABEL} · 已审核修正版`
      : (file.precision === 'native' ? `${PUBLIC_VERSION_LABEL} · 原始精度` : PUBLIC_VERSION_LABEL)
    return provenance && provenance !== '未标明' ? `${base} · 溯源 ${provenance}` : base
  }
  return version
}
function versionLabel(file) {
  const label = batchVersionLabel(file)
  return file?.previewOnly === true ? `${label} · 本机研究预览（${file.previewName || ''}）` : label
}
const layerLabels = { maritime: '十段线', county: '县级', prefecture: '地级', province: '省级' }
function layerName(file) {
  return file && file.layer ? (layerLabels[file.layer] || file.layer) : ''
}
const listText = computed(() => chosen.value.filter(file => file.metaReady).map(file => {
  return `${file.year}${file.layer ? ' ' + layerName(file) : ''}${file.whole === true ? ' 四层整包' : ''}\t${file.format.toUpperCase()}\t${file.bytes} bytes\t${versionLabel(file)}\t${location.origin}${file.url}`
}).join('\n'))

function size(bytes) {
  if (bytes === null) return '未知'
  if (bytes === 0) return '0 B'
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB']
  const index = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), units.length - 1)
  return `${(bytes / 1024 ** index).toFixed(index ? 2 : 0)} ${units[index]}`
}

function missingSizeText(file) {
  const state = file.sizeStates[activeFormat.value]
  return state === 'loading' ? '正在计算…' : state === 'error' ? '计算失败' : '选择该年计算'
}

function resolveSize(file) {
  if (file.year === String(props.year)) emit('retry-size')
  else emit('select-year', Number(file.year))
}

async function calculateChosenSizes() {
  if (calculating.value || working.value || activeFormat.value === 'gpkg' || hasLayerRows.value) return
  const format = activeFormat.value
  const years = chosen.value.filter(file => file.bytes === null).map(file => file.year)
  if (!years.length) return
  const id = ++calculationId
  calculating.value = true
  notice.value = ''
  for (const year of years) {
    if (id !== calculationId || unmounted || activeFormat.value !== format) break
    const file = files.value.find(item => item.year === year)
    if (!file || file.bytes !== null) continue
    calculatingYear.value = year
    emit('select-year', Number(year))
    await nextTick()
    if (id !== calculationId || unmounted || activeFormat.value !== format) break
    await props.calculateSize()
  }
  if (id === calculationId) {
    calculating.value = false
    calculatingYear.value = null
    notice.value = totalBytes.value === null ? '部分大小计算失败，请重试。' : '所选年份的大小已计算完成。'
  }
}
function cancelCalculation() {
  calculationId++
  calculating.value = false
  calculatingYear.value = null
  notice.value = '已停止后续计算；当前请求完成后会保留结果。'
}

function show() {
  previousFocus = document.activeElement
  visible.value = true
  notice.value = ''
  results.value = []
  retryQueue.value = []
  batchDirectory.value = ''
  selected.value = files.value.some(file => file.year === String(props.year)) ? [String(props.year)] : []
  rangeStart.value = files.value[0]?.year ?? ''
  rangeEnd.value = files.value.at(-1)?.year ?? ''
  nextTick(() => dialog.value?.focus())
}
function close() {
  if (working.value) return
  if (calculating.value) cancelCalculation()
  visible.value = false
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
  const base = file.layer ? `CTAmap_${file.year}_${file.layer}` : `CTAmap_${file.year}`
  if (file.format !== 'gpkg') return `${base}_${file.format.toUpperCase()}.zip`
  const version = file.version?.replace(/[^a-zA-Z0-9._-]/g, '_').slice(0, 100)
  return version ? `${base}_${version}.gpkg` : `${base}.gpkg`
}
async function startDownload(retry = false) {
  const source = (retry === true ? retryQueue.value : chosen.value).filter(file => file.metaReady)
  if (!source.length || working.value || !supportsDirectory || formatError.value) return
  const queue = source.map(file => ({ ...file }))
  working.value = true
  controller = new AbortController()
  const signal = controller.signal
  // The directory picker must be invoked directly in the user's click gesture.
  let directory
  try { directory = await window.showDirectoryPicker({ mode: 'readwrite' }) }
  catch (err) {
    if (err.name !== 'AbortError') notice.value = `无法选择目录：${err.message}`
    working.value = false
    controller = null
    return
  }
  if (unmounted || signal.aborted) {
    if (!unmounted) notice.value = '已取消下载。'
    working.value = false
    controller = null
    return
  }
  results.value = []
  retryQueue.value = [...queue]
  batchDirectory.value = ''
  notice.value = ''
  try {
    const parent = directory
    let name
    for (let attempt = 0; attempt < 10; attempt++) {
      name = `CTAmap_${crypto.randomUUID()}`
      try {
        await parent.getDirectoryHandle(name)
        continue
      } catch (err) {
        if (err.name === 'TypeMismatchError') continue
        if (err.name !== 'NotFoundError') throw err
      }
      // A file with the same name also blocks directory creation.
      try {
        await parent.getFileHandle(name)
        continue
      } catch (err) {
        if (err.name !== 'NotFoundError') throw err
      }
      if (signal.aborted) throw new DOMException('已取消', 'AbortError')
      directory = await parent.getDirectoryHandle(name, { create: true })
      batchDirectory.value = name
      break
    }
    if (!batchDirectory.value) throw new Error('无法创建新目录，请重试')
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
        const yearHeader = response.headers.get('X-CTAmap-Year')
        if (yearHeader !== String(file.year)) throw new Error('响应年份与请求不一致，请重新读取清单')
        const layerHeader = response.headers.get('X-CTAmap-Layer')
        const formatHeader = response.headers.get('X-CTAmap-Format')
        if (file.layer) {
          if (layerHeader !== file.layer) throw new Error('响应图层与请求不一致，请重新读取清单')
          if (formatHeader !== file.format) throw new Error('响应格式与请求不一致，请重新读取清单')
          if (response.headers.get('X-CTAmap-Material-Version') !== (file.materialVersion || '')) {
            throw new Error('响应物料版本与请求不一致，请重新读取清单')
          }
          if (response.headers.get('X-CTAmap-Source-SHA256') !== (file.sourceSha256 || '')) {
            throw new Error('响应源摘要与请求不一致，请重新读取清单')
          }
        } else if (layerHeader !== null) {
          throw new Error('整年下载响应不应包含图层标识，请重新读取清单')
        }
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
        retryQueue.value = retryQueue.value.filter(item => item.year !== file.year)
      } catch (err) {
        if (writable) { try { await writable.abort() } catch {} }
        results.value.push({ year: file.year, message: signal.aborted || err.name === 'AbortError' ? '已取消' : (err.message || '下载失败'), ok: false })
        if (signal.aborted || err.name === 'AbortError') break
      }
    }
    notice.value = signal.aborted ? '已取消后续下载，可重试未完成的年份。' : '下载任务结束，请查看各年份结果。'
  } catch (err) {
    notice.value = signal.aborted || err.name === 'AbortError' ? '已取消下载，可重试未完成的年份。' : `无法创建下载目录：${err.message || '未知错误'}`
  } finally {
    working.value = false
    currentYear.value = null
    controller = null
  }
}
function cancelDownload() { controller?.abort(); notice.value = '正在取消…' }
onBeforeUnmount(() => { unmounted = true; calculationId++; controller?.abort() })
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
          <p v-if="allNative" class="batch-version-note" role="note">当前为 CTAmap 团队修订公开版（1949–2026）原始精度数据，几何保留原始顶点；R1/R2 仅作溯源标识，详见各年度标注。</p>
          <p v-if="formatError" class="batch-state" role="alert">{{ formatError }}</p>
          <p v-else-if="!files.length" class="batch-state">当前没有可下载的年度文件。</p>
          <template v-else>
            <p v-if="totalBytes === null" class="batch-hint">部分大小尚未提供，可按需串行计算所选年份。</p>
            <p v-if="calculating" class="batch-hint" role="status">正在计算 {{ calculatingYear }} 年大小…</p>
            <div class="batch-controls">
              <div class="batch-range"><label>从 <select v-model="rangeStart" :disabled="working"><option v-for="file in files" :key="file.year" :value="file.year">{{ file.year }}</option></select></label><label>至 <select v-model="rangeEnd" :disabled="working"><option v-for="file in files" :key="file.year" :value="file.year">{{ file.year }}</option></select></label><button type="button" :disabled="working" @click="addRange">添加区间</button></div>
              <button class="batch-text-button" type="button" :disabled="working || !selected.length" @click="selected = []">清空选择</button>
            </div>
            <div class="batch-years" aria-label="选择下载年份"><label v-for="file in files" :key="file.year" class="batch-year" :class="{ active: selected.includes(file.year) }" :title="versionLabel(file)"><input v-model="selected" type="checkbox" :value="file.year" :disabled="working" :aria-label="`${file.year} 年`"><span>{{ file.year }}</span></label></div>
            <div class="batch-summary"><strong>已选 {{ chosen.length }} 年 · {{ activeFormat.toUpperCase() }}</strong><span>合计 {{ totalBytes === null ? '待补齐所选年份大小' : size(totalBytes) }}</span></div>
            <div v-if="chosen.length" class="batch-list" aria-label="已选文件信息">
              <div v-for="file in chosen" :key="file.year" class="batch-file"><div><strong>{{ file.year }}</strong><span>{{ file.format.toUpperCase() }} · {{ file.bytes === null ? missingSizeText(file) : size(file.bytes) }}<template v-if="file.bytes !== null"> · {{ file.bytes.toLocaleString() }} 字节</template> · {{ versionLabel(file) }}<template v-if="file.layer"> · {{ layerName(file) }}</template><template v-if="file.whole === true"> · 真实四层整包</template></span> <button v-if="!file.layer && file.bytes === null && file.sizeStates[activeFormat] !== 'loading' && activeFormat !== 'gpkg'" type="button" :disabled="working || calculating" @click="resolveSize(file)">{{ file.sizeStates[activeFormat] === 'error' && file.year === String(props.year) ? '重试' : '计算大小' }}</button></div><a v-if="!working && file.metaReady" :href="file.url" :download="filename(file)">下载链接 ↗</a><span v-if="!working && !file.metaReady" class="batch-missing">{{ file.linkBlockReason === 'untrusted' ? '非可信原精度，不提供链接' : '该格式元数据未提供' }}</span><small v-if="file.metaReady">{{ file.url }}</small></div>
            </div>
            <div class="batch-actions"><button v-if="!hasLayerRows && activeFormat !== 'gpkg' && totalBytes === null && !calculating" type="button" :disabled="!chosen.length || working" @click="calculateChosenSizes">计算所选大小</button><button v-if="calculating" type="button" @click="cancelCalculation">取消计算</button><button type="button" :disabled="!chosen.length || working || totalBytes === null || !allChosenReady" @click="copyList">复制列表</button><button type="button" :disabled="!chosen.length || working || totalBytes === null || !allChosenReady" @click="exportList">导出列表</button><button v-if="supportsDirectory" ref="downloadButton" class="batch-primary" type="button" :disabled="!chosen.length || working || calculating || !allChosenReady" @click="startDownload">选择目录并逐年下载</button><button v-if="supportsDirectory && retryQueue.length && !working" type="button" :disabled="calculating" @click="startDownload(true)">重试未完成的年份</button><button v-if="working" ref="cancelButton" class="batch-cancel" type="button" @click="cancelDownload">取消下载</button></div>
            <p class="batch-hint">{{ supportsDirectory ? '每次下载或重试会在所选目录下创建随机子目录；已有同名文件会跳过。' : '当前浏览器不支持目录下载，请使用逐年下载链接或导出下载列表。' }}</p>
            <p v-if="batchDirectory" class="batch-hint">本次子目录：{{ batchDirectory }}</p>
            <button type="button" :disabled="working || calculating" @click="emit('refresh-files')">重新读取文件清单</button>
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
.batch-trigger { border: 1px solid #087f78; border-radius: var(--radius-control); padding: .72rem 1.05rem; background: #087f78; color: white; font-weight: 700; cursor: pointer; }
.batch-trigger span { margin-right: .35rem; font-size: 1.1em; }
.batch-overlay { position: fixed; inset: 0; z-index: 9999; display: grid; place-items: center; padding: 20px; background: rgba(12,31,42,.57); }
.batch-dialog { box-sizing: border-box; width: min(780px, 100%); max-height: min(90vh, 900px); display: flex; flex-direction: column; overflow: hidden; background: #faf9f5; color: #142f40; border-radius: var(--radius-dialog); box-shadow: 0 24px 80px #0c1f2a55; font-family: var(--font-sans); }
.batch-dialog *, .batch-dialog *::before, .batch-dialog *::after { box-sizing: border-box; }
.batch-header { display: flex; justify-content: space-between; gap: 1rem; padding: 28px 30px 20px; border-bottom: 1px solid #dce5df; }
.batch-header > div { min-width: 0; }
.batch-eyebrow { color: #087f78; font-size: .69rem; letter-spacing: .16em; font-weight: 800; }
.batch-header h2 { margin: .45rem 0 .35rem; font-family: var(--font-serif); font-size: 1.5rem; line-height: 1.3; overflow-wrap: anywhere; }
.batch-header p, .batch-hint { margin: 0; color: #62777b; font-size: .86rem; line-height: 1.6; }
.batch-close { border: 0; border-radius: var(--radius-control); background: transparent; color: #536e73; font-size: 1.8rem !important; line-height: 1; cursor: pointer; align-self: flex-start; }
.batch-body { overflow-y: auto; padding: 22px 30px 30px; }
.batch-state { padding: 1rem 0; color: #536e73; }
.batch-version-note { margin: 0 0 14px; padding: 10px 12px; border-left: 3px solid #087f78; background: #eaf4f1; color: #264b50; font-size: .84rem; line-height: 1.65; }
.batch-controls,.batch-range,.batch-summary,.batch-actions { display: flex; align-items: center; gap: .65rem; flex-wrap: wrap; }
.batch-controls { justify-content: space-between; margin-bottom: 16px; }
.batch-range label { display: flex; align-items: center; gap: .4rem; min-width: 0; color: #536e73; font-size: .85rem; }
.batch-dialog select,.batch-dialog button:not(.batch-close) { max-width: 100%; border: 1px solid #cbdcd7; border-radius: var(--radius-control); background: white; color: #142f40; padding: .5rem .7rem; cursor: pointer; }
.batch-dialog button:disabled { opacity: .48; cursor: not-allowed; }
.batch-trigger:focus-visible,.batch-dialog button:focus-visible,.batch-dialog select:focus-visible,.batch-dialog input:focus-visible,.batch-dialog a:focus-visible { outline: 2px solid var(--teal); outline-offset: 2px; }
.batch-dialog .batch-text-button { border: 0 !important; background: transparent !important; color: #087f78 !important; }
.batch-years { display: grid; grid-template-columns: repeat(auto-fill,minmax(76px,1fr)); gap: 8px; max-height: 200px; overflow: auto; padding: 2px; }
.batch-year { display: flex; align-items: center; justify-content: center; gap: .3rem; min-width: 0; border: 1px solid #d9e3de; border-radius: var(--radius-control); padding: .55rem .3rem; background: #fff; cursor: pointer; font-size: .85rem; }
.batch-year.active { background: #e6f3ef; border-color: #087f78; color: #076c67; font-weight: 700; }
.batch-year input { accent-color: #087f78; margin: 0; }
.batch-summary { justify-content: space-between; margin: 22px 0 10px; color: #087f78; font-size: .9rem; }
.batch-list { max-height: 240px; overflow: auto; border: 1px solid #dce5df; border-radius: var(--radius-card); background: #fff; }
.batch-file { display: grid; grid-template-columns: 1fr auto; gap: 4px 12px; padding: 11px 13px; border-bottom: 1px solid #edf1ee; font-size: .85rem; }
.batch-file:last-child { border: 0; }.batch-file > div { min-width: 0; }.batch-file strong { margin-right: .65rem; }.batch-file span,.batch-file small { color: #62777b; overflow-wrap: anywhere; }.batch-file a { color: #087f78; font-weight: 700; }.batch-file small { grid-column: 1 / -1; }
.batch-actions { margin-top: 18px; }.batch-dialog .batch-primary { background: #087f78 !important; border-color: #087f78 !important; color: white !important; font-weight: 700; }.batch-dialog .batch-cancel { color: #9a4132 !important; }
.batch-hint { margin-top: 10px; }.batch-progress { margin-top: 16px; }.batch-progress div { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 10px; font-size: .85rem; }.batch-progress progress { width: 100%; height: 10px; accent-color: #087f78; }.batch-progress small { color: #62777b; }.batch-notice { color: #087f78; font-size: .85rem; }.batch-results { margin: 10px 0 0; padding-left: 1.2rem; font-size: .85rem; line-height: 1.7; }.batch-results .failed { color: #a34332; }
@media (max-width: 560px) { .batch-overlay { padding: 10px; }.batch-dialog { max-height: 94vh; border-radius: var(--radius-dialog); }.batch-header { padding: 22px 18px 16px; }.batch-body { padding: 18px; }.batch-header h2 { font-size: 1.25rem; }.batch-file { grid-template-columns: 1fr; }.batch-file small { grid-column: auto; }.batch-actions button { flex: 1 1 auto; } }
</style>
