<script setup>
import { defineAsyncComponent, defineComponent, h, onBeforeUnmount, ref } from 'vue'

// 编辑器 chunk 懒加载：任一 chunk 延迟或失败时都立即展示明确的加载/错误界面，
// 错误界面提供页面内重试入口，避免出现整块空白。
const EDITOR_LOAD_DELAY_MS = 0
const EDITOR_LOAD_TIMEOUT_MS = 20000

function createEditorLoadingComponent(label) {
  return defineComponent({
    name: `EditorLoading-${label}`,
    setup() {
      return () =>
        h(
          'div',
          {
            class: 'wrap view-loading editor-async-state',
            role: 'status',
            'aria-live': 'polite',
            'aria-busy': 'true',
            'data-editor-async': label,
            'data-editor-async-state': 'loading'
          },
          `正在加载${label}…`
        )
    }
  })
}

function createEditorLoadErrorComponent(label, retry) {
  return defineComponent({
    name: `EditorLoadError-${label}`,
    props: {
      error: { type: [Error, Object, String], default: null }
    },
    setup(props) {
      return () => {
        const raw =
          (props.error && typeof props.error === 'object' && typeof props.error.message === 'string' && props.error.message) ||
          (typeof props.error === 'string' ? props.error : '')
        // 仅用于识别超时状态；原始错误文本、请求地址、开发栈与毫秒字段一律不进入界面。
        const timedOut = /timed[\s_-]*out|timeout|加载超时|超时/i.test(raw)
        const message = timedOut
          ? `${label}加载超时，请检查网络后重试。`
          : `${label}暂时未能加载，请稍后重试。`
        return h(
          'section',
          {
            class: 'wrap view-error editor-async-state',
            role: 'alert',
            'data-editor-async': label,
            'data-editor-async-state': 'error'
          },
          [
            h('p', { class: 'view-error__eyebrow' }, '编辑器加载失败'),
            h('h1', { class: 'view-error__title' }, `${label}暂时未能加载`),
            h('p', { class: 'view-error__hint' }, '可能是网络中断或资源更新，请重试加载，或返回首页继续浏览。'),
            h('p', { class: 'view-error__message', role: 'status' }, message),
            h('p', { class: 'view-error__actions' }, [
              h(
                'button',
                {
                  class: 'view-error__action',
                  type: 'button',
                  'data-editor-retry': label,
                  onClick: retry
                },
                '重试加载'
              ),
              h(
                'button',
                {
                  class: 'view-error__action',
                  type: 'button',
                  onClick: () => window.location.reload()
                },
                '重新加载页面'
              ),
              h('a', { class: 'view-error__action', href: '/' }, '返回首页')
            ])
          ]
        )
      }
    }
  })
}

// 浏览器会缓存失败的动态 import 结果；重新加载页面是可靠的 chunk 重试入口，
// 且失败发生在编辑器挂载前，不丢失编辑内容。
function retryEditorChunkLoad() {
  window.location.reload()
}

const AttributeLoading = createEditorLoadingComponent('属性编辑器')
const TopologyLoading = createEditorLoadingComponent('边界编辑器')
const AttributeLoadError = createEditorLoadErrorComponent('属性编辑器', retryEditorChunkLoad)
const TopologyLoadError = createEditorLoadErrorComponent('边界编辑器', retryEditorChunkLoad)

// /edit 与 /edit?mode=attributes 互斥渲染：两个编辑器各自懒加载，
// 属性模式不再下发拓扑编辑器及其 jsts 依赖，地图模式也不预载属性编辑器。
const AttributeEditor = defineAsyncComponent({
  loader: () => import('../editor/AttributeEditor.vue'),
  loadingComponent: AttributeLoading,
  errorComponent: AttributeLoadError,
  delay: EDITOR_LOAD_DELAY_MS,
  timeout: EDITOR_LOAD_TIMEOUT_MS,
  suspensible: false
})
const TopologyEditor = defineAsyncComponent({
  loader: () => import('../editor/TopologyEditor.vue'),
  loadingComponent: TopologyLoading,
  errorComponent: TopologyLoadError,
  delay: EDITOR_LOAD_DELAY_MS,
  timeout: EDITOR_LOAD_TIMEOUT_MS,
  suspensible: false
})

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
    <div class="editor-switch">
      <span class="editor-switch__tag">匿名协作 · 无需登录</span>
      <button type="button" @click="leaveAttributes">返回地图编辑</button>
    </div>
    <AttributeEditor />
  </div>
  <TopologyEditor v-else />
</template>

<style scoped>
.editor-switch {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 12px;
  width: min(1320px, calc(100% - 32px));
  margin: 16px auto 0;
  color: #142f40;
}

.editor-switch__tag {
  display: inline-flex;
  align-items: center;
  padding: 2px 9px;
  border: 1px solid rgba(8, 127, 120, 0.26);
  border-radius: 999px;
  background: rgba(8, 127, 120, 0.07);
  color: #05635e;
  font-size: 12px;
  font-weight: 600;
}

.editor-switch button {
  padding: 8px 14px;
  border: 1px solid #087f78;
  border-radius: 6px;
  background: #fffdf8;
  color: #05635e;
  font: inherit;
  cursor: pointer;
}

.editor-switch button:hover {
  background: #fff;
}

.editor-switch button:focus-visible {
  outline: 2px solid #087f78;
  outline-offset: 2px;
}

@media (max-width: 640px) {
  .editor-switch {
    width: calc(100% - 16px);
    margin-top: 8px;
  }
}
</style>
