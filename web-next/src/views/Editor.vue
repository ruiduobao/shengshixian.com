<script setup>
import { defineAsyncComponent, onBeforeUnmount, ref } from 'vue'

// /edit 与 /edit?mode=attributes 互斥渲染：两个编辑器各自懒加载，
// 属性模式不再下发拓扑编辑器及其 jsts 依赖，地图模式也不预载属性编辑器。
const AttributeEditor = defineAsyncComponent(() => import('../editor/AttributeEditor.vue'))
const TopologyEditor = defineAsyncComponent(() => import('../editor/TopologyEditor.vue'))

const attributes = new URLSearchParams(window.location.search).get('mode') === 'attributes'
const attributeDirty = ref(false)
function leaveAttributes() {
  if (attributeDirty.value && !window.confirm('属性编辑可能有未保存内容，确定离开吗？')) return
  attributeDirty.value = false
  const url = new URL(window.location.href)
  url.searchParams.delete('mode')
  window.location.assign(url.href)
}
function beforeUnload(event) {
  if (!attributes || !attributeDirty.value) return
  event.preventDefault()
  event.returnValue = ''
}
window.addEventListener('beforeunload', beforeUnload)
onBeforeUnmount(() => window.removeEventListener('beforeunload', beforeUnload))
</script>

<template>
  <div v-if="attributes" @input="attributeDirty = true">
    <div class="editor-switch"><button type="button" @click="leaveAttributes">返回地图编辑</button></div>
    <AttributeEditor />
  </div>
  <TopologyEditor v-else />
</template>

<style scoped>
.editor-switch { width: min(1320px, calc(100% - 32px)); margin: 16px auto 0; }
.editor-switch button { padding: 8px 14px; border: 1px solid #087f78; border-radius: 6px; background: white; color: #075f5a; cursor: pointer; }
</style>
