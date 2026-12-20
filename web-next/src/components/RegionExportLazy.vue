<script setup>
import { nextTick, ref, shallowRef } from 'vue'

// RegionExport 延迟外壳：首屏只保留原 .re-trigger 按钮，用户点击后才动态加载
// RegionExport.vue（连同 SHP/KML/图片导出模块），避免导出代码进入 Atlas/Compare 首屏包。
// props 与原组件保持一致；弹窗行为、按钮文案与导出结果由原组件保持不变。
const props = defineProps({
  year: { type: [String, Number], default: '' },
  level: { type: String, default: '' },
  province: { type: [String, Number], default: '' },
  featureId: { type: [String, Number], default: '' },
  selectedOnly: { type: Boolean, default: false },
  feature: { type: Object, default: null }
})

const dialogComponent = shallowRef(null)
const mounted = ref(false)
const openTrigger = ref(0)
const opening = ref(false)

async function openDialog() {
  if (opening.value) return
  opening.value = true
  try {
    if (!dialogComponent.value) {
      const module = await import('./RegionExport.vue')
      dialogComponent.value = module.default
    }
    mounted.value = true
    await nextTick()
    openTrigger.value += 1
  } catch {
    // 动态块加载失败时允许再次点击重试，页面其余功能不受影响。
    mounted.value = false
    dialogComponent.value = null
    openTrigger.value = 0
  } finally {
    opening.value = false
  }
}
</script>

<template>
  <button type="button" class="re-trigger" @click="openDialog">{{ selectedOnly ? '下载' : '导出当前范围' }}</button>
  <component
    :is="dialogComponent"
    v-if="mounted && dialogComponent"
    :year="year"
    :level="level"
    :province="province"
    :feature-id="featureId"
    :feature="feature"
    :selected-only="selectedOnly"
    :hide-trigger="true"
    :open-trigger="openTrigger"
  />
</template>

<style scoped>
.re-trigger {
  border: 1px solid #1c716d;
  border-radius: var(--radius-control);
  background: #1c716d;
  color: #fff;
  font: inherit;
  font-size: .875rem;
  font-weight: 600;
  cursor: pointer;
  padding: .48rem .8rem;
  line-height: 1.3;
}
.re-trigger:hover { background: #155d59; }
.re-trigger:focus-visible { outline: 2px solid var(--teal); outline-offset: 2px; }
</style>
