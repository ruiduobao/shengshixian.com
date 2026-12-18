<script setup>
import { computed, defineComponent, h, onBeforeUnmount, ref, watch } from 'vue'

// XYZ tiles use Web Mercator; TopologyCanvas uses linear longitude/latitude.
const MAX_LAT = 85.0511287798066
const clamp = (value, min, max) => Math.max(min, Math.min(max, value))
const latFromY = y => Math.atan(Math.sinh(Math.PI * (1 - 2 * y))) * 180 / Math.PI
const yFromLat = lat => (1 - Math.asinh(Math.tan(clamp(lat, -MAX_LAT, MAX_LAT) * Math.PI / 180)) / Math.PI) / 2

const props = defineProps({
  source: { type: Object, default: null },
  base: { type: Object, required: true },
  zoom: { type: Number, default: 1 },
  pan: { type: Object, default: () => ({ x: 0, y: 0 }) },
  opacity: { type: Number, default: 1 },
  viewportWidth: { type: Number, default: 1000 },
  viewportHeight: { type: Number, default: 600 },
  screenScale: { type: Number, default: 1 },
  maxTiles: { type: Number, default: 64 }
})
const emit = defineEmits(['tile-error'])
const clip = computed(() => {
  const { x, y } = props.pan || {}
  if (![x, y, props.zoom, props.viewportWidth, props.viewportHeight].every(Number.isFinite) || props.zoom <= 0 || props.viewportWidth <= 0 || props.viewportHeight <= 0) return null
  return { x: -x / props.zoom, y: -y / props.zoom, width: props.viewportWidth / props.zoom, height: props.viewportHeight / props.zoom }
})

const tiles = computed(() => {
  const { cx, cy, scale } = props.base || {}
  const { x: panX, y: panY } = props.pan || {}
  const { viewportWidth: width, viewportHeight: height, zoom, screenScale } = props
  if (!props.source || typeof props.source.url !== 'function' || ![cx, cy, scale, panX, panY, width, height, zoom, screenScale].every(Number.isFinite) || scale <= 0 || zoom <= 0 || screenScale <= 0 || width <= 0 || height <= 0 || !Number.isFinite(props.opacity) || props.opacity <= 0) return []
  const left = cx + ((-panX / zoom) - width / 2) / scale
  const right = cx + (((width - panX) / zoom) - width / 2) / scale
  const north = cy + (height / 2 - (-panY / zoom)) / scale
  const south = cy + (height / 2 - ((height - panY) / zoom)) / scale
  if (right <= -180 || left >= 180 || south >= MAX_LAT || north <= -MAX_LAT) return []
  const sourceMax = Number.isFinite(props.source.maxZoom) ? clamp(Math.floor(props.source.maxZoom), 0, 22) : 19
  let z = clamp(Math.ceil(Math.log2(360 * scale * zoom * screenScale / 256)), 0, sourceMax)
  const limit = Number.isFinite(props.maxTiles) ? clamp(Math.floor(props.maxTiles), 1, 256) : 64
  let bounds
  do {
    const n = 2 ** z
    const x0 = clamp(Math.floor((clamp(left, -180, 180) + 180) / 360 * n), 0, n - 1)
    const x1 = clamp(Math.ceil((clamp(right, -180, 180) + 180) / 360 * n) - 1, 0, n - 1)
    const y0 = clamp(Math.floor(yFromLat(north) * n), 0, n - 1)
    const y1 = clamp(Math.ceil(yFromLat(south) * n) - 1, 0, n - 1)
    bounds = { n, x0, x1, y0, y1 }
    if ((x1 - x0 + 1) * (y1 - y0 + 1) <= limit || z === 0) break
    z--
  } while (true)
  const result = []
  for (let y = bounds.y0; y <= bounds.y1; y++) for (let x = bounds.x0; x <= bounds.x1; x++) {
    const lon0 = x / bounds.n * 360 - 180
    const lon1 = (x + 1) / bounds.n * 360 - 180
    const lat0 = latFromY(y / bounds.n)
    const lat1 = latFromY((y + 1) / bounds.n)
    result.push({ z, x, y, n: bounds.n, lat0, lat1,
      left: width / 2 + (lon0 - cx) * scale,
      top: height / 2 - (lat0 - cy) * scale,
      width: (lon1 - lon0) * scale,
      height: (lat0 - lat1) * scale })
  }
  return result
})

// A canvas resamples each tile in geographic latitude, avoiding the nonlinear
// vertical displacement caused by stretching a Mercator tile as one image.
const SatelliteTile = defineComponent({
  props: { tile: { type: Object, required: true }, source: { type: Object, required: true } },
  emits: ['tile-error'],
  setup(tileProps, { emit: tileEmit }) {
    const canvas = ref(null)
    let image = null
    let generation = 0
    function load() {
      const current = ++generation
      if (image) { image.onload = null; image.onerror = null }
      const tile = tileProps.tile
      const context = canvas.value?.getContext('2d')
      if (!context) return
      context.clearRect(0, 0, 256, 256)
      let url
      const fail = () => { if (current === generation) tileEmit('tile-error', { sourceId: tileProps.source.id, z: tile.z, x: tile.x, y: tile.y, url }) }
      try { url = tileProps.source.url(tile.z, tile.x, tile.y) } catch { fail(); return }
      if (typeof url !== 'string' || !url) { fail(); return }
      image = new Image()
      // 图源可声明自己的 referrer 策略；默认不外发 referrer。
      // 画布只绘制不回读像素，因此无需强制 crossOrigin；所选图源服务端均支持 CORS *。
      image.referrerPolicy = tileProps.source.referrerPolicy || 'no-referrer'
      image.onload = () => {
        if (current !== generation) return
        try {
          const sourceWidth = image.naturalWidth, sourceHeight = image.naturalHeight
          if (!sourceWidth || !sourceHeight) { fail(); return }
          for (let row = 0; row < 256; row++) {
            const latTop = tile.lat0 + (tile.lat1 - tile.lat0) * row / 256
            const latBottom = tile.lat0 + (tile.lat1 - tile.lat0) * (row + 1) / 256
            const sy0 = clamp((yFromLat(latTop) * tile.n - tile.y) * sourceHeight, 0, sourceHeight)
            const sy1 = clamp((yFromLat(latBottom) * tile.n - tile.y) * sourceHeight, 0, sourceHeight)
            if (sy1 > sy0) context.drawImage(image, 0, sy0, sourceWidth, sy1 - sy0, 0, row, 256, 1)
          }
        } catch { fail() }
      }
      image.onerror = fail
      image.src = url
    }
    watch([() => tileProps.source, () => tileProps.source.id, () => tileProps.source.url, () => tileProps.source.referrerPolicy, () => tileProps.tile.z, () => tileProps.tile.x, () => tileProps.tile.y, canvas], load, { immediate: true })
    onBeforeUnmount(() => { generation++; if (image) { image.onload = null; image.onerror = null } })
    return () => h('foreignObject', { x: tileProps.tile.left, y: tileProps.tile.top, width: tileProps.tile.width, height: tileProps.tile.height, 'pointer-events': 'none' }, [
      h('canvas', { ref: canvas, xmlns: 'http://www.w3.org/1999/xhtml', width: 256, height: 256, style: 'display:block;width:100%;height:100%;pointer-events:none' })
    ])
  }
})
</script>

<template>
  <g class="satellite-tiles" :opacity="Number.isFinite(opacity) ? clamp(opacity, 0, 1) : 0" pointer-events="none" aria-hidden="true">
    <svg v-if="clip" :x="clip.x" :y="clip.y" :width="clip.width" :height="clip.height" :viewBox="`${clip.x} ${clip.y} ${clip.width} ${clip.height}`" overflow="hidden" pointer-events="none">
      <SatelliteTile v-for="tile in tiles" :key="`${source.id}:${tile.z}:${tile.x}:${tile.y}`" :tile="tile" :source="source" @tile-error="emit('tile-error', $event)" />
    </svg>
  </g>
</template>
