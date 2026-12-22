<script setup>
import { computed, onBeforeUnmount, ref, shallowRef, watch } from 'vue'
import {
  normalizeFeatureIdentity,
  sharedChangesIndexStore
} from '../atlas/eventLink.js'

const props = defineProps({
  feature: { type: Object, default: null },
  displayName: { type: String, default: '' }
})
const emit = defineEmits(['name-search'])

const status = ref('idle')
const index = shallowRef(null)
let disposed = false
let requestVersion = 0

const identity = computed(() => normalizeFeatureIdentity(props.feature))
const matches = computed(() => {
  if (status.value !== 'ready' || !index.value || !identity.value) return []
  return index.value.find(identity.value)
})
const displayLabel = computed(() => {
  const value = String(props.displayName || props.feature?.name || '').trim()
  return value.length > 60 ? `${value.slice(0, 60)}…` : value
})

function ensureLoaded(force = false) {
  if (!identity.value || disposed) return
  if (index.value) {
    status.value = 'ready'
    return
  }
  const cached = sharedChangesIndexStore.peek()
  if (cached) {
    index.value = cached
    status.value = 'ready'
    return
  }
  if (status.value === 'loading') return
  if (status.value === 'error' && !force) return
  status.value = 'loading'
  const version = ++requestVersion
  sharedChangesIndexStore.load()
    .then((built) => {
      if (disposed || version !== requestVersion) return
      index.value = built
      status.value = 'ready'
    })
    .catch(() => {
      if (disposed || version !== requestVersion) return
      status.value = 'error'
    })
}

function retry() {
  if (status.value === 'loading') return
  ensureLoaded(true)
}

function eventMeta(match) {
  const parts = []
  if (match.type) parts.push(match.type)
  if (match.beforeName && match.afterName && match.beforeName !== match.afterName) {
    parts.push(`${match.beforeName} → ${match.afterName}`)
  } else {
    const name = match.afterName || match.beforeName || match.name
    if (name) parts.push(name)
  }
  return parts.join(' · ')
}

function sideLabel(match) {
  if (!match.sides || !match.sides.length) return ''
  if (match.sides.length > 1) return '命中变更前与变更后'
  return match.sides[0] === 'before' ? '当前快照对应变更前' : '当前快照对应变更后'
}

watch(identity, (next) => {
  if (next) ensureLoaded()
}, { immediate: true })

onBeforeUnmount(() => {
  disposed = true
})
</script>

<template>
  <section class="event-links" aria-label="历年事件与出处">
    <div class="event-links__head">
      <h3 class="event-links__title">历年事件</h3>
      <span class="event-links__scope">按要素标识、年份、层级精确匹配</span>
    </div>

    <p v-if="identity && status === 'loading'" class="event-links__hint" role="status">
      正在查找与当前要素精确匹配的历史事件…
    </p>
    <p v-else-if="identity && status === 'error'" class="event-links__hint event-links__hint--warn" role="alert">
      历史事件索引暂时未能加载。
      <button type="button" class="event-links__retry" @click="retry">重试</button>
    </p>
    <template v-else-if="identity && matches.length">
      <ul class="event-links__list">
        <li v-for="match in matches" :key="match.id">
          <a
            class="event-links__item"
            :href="match.href"
            :title="`打开 ${match.year} 年事件 ${match.id} 的具体出处`"
          >
            <span class="event-links__year">{{ match.year }} 年</span>
            <span class="event-links__body">
              <strong class="event-links__event-title">{{ match.title }}</strong>
              <small v-if="eventMeta(match)" class="event-links__meta">{{ eventMeta(match) }}</small>
              <small class="event-links__sub">
                <code>{{ match.id }}</code>
                <span v-if="sideLabel(match)"> · {{ sideLabel(match) }}</span>
              </small>
            </span>
          </a>
        </li>
      </ul>
      <p class="event-links__count">共 {{ matches.length }} 条精确匹配事件，点击打开对应出处。</p>
    </template>
    <p v-else-if="identity" class="event-links__hint">
      未找到与当前要素身份精确匹配的历史事件。
    </p>
    <p v-else class="event-links__hint">
      当前要素缺少完整身份字段（要素标识 / 年份 / 层级），无法按身份匹配。
    </p>

    <button v-if="displayLabel" type="button" class="event-links__name" @click="emit('name-search')">
      按名称查「{{ displayLabel }}」历年事件
    </button>
    <p v-if="displayLabel" class="event-links__note">按名称查仅按名称检索，同名不视为同一要素。</p>
  </section>
</template>

<style scoped>
.event-links {
  display: grid;
  gap: 6px;
  margin: 8px 0 6px;
  padding: 8px 10px;
  border: 1px solid var(--line, #e3ded2);
  border-radius: var(--radius-xs, 4px);
  background: rgba(255, 255, 255, 0.62);
  color: var(--ink, #142f40);
  font-size: 12px;
  line-height: 1.5;
}
.event-links__head {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 4px 8px;
}
.event-links__title {
  margin: 0;
  font-size: 12.5px;
  font-weight: 700;
  color: var(--ink, #142f40);
}
.event-links__scope {
  font-size: 10.5px;
  color: var(--ink-muted, #6b7f8a);
}
.event-links__hint,
.event-links__count,
.event-links__note {
  margin: 0;
  font-size: 11px;
  color: var(--ink-soft, #3c5766);
  overflow-wrap: anywhere;
}
.event-links__hint--warn {
  color: #7c4d0d;
}
.event-links__list {
  display: grid;
  gap: 5px;
  margin: 0;
  padding: 0;
  list-style: none;
}
.event-links__item {
  display: flex;
  align-items: flex-start;
  gap: 7px;
  padding: 6px 7px;
  border: 1px solid var(--line, #e3ded2);
  border-radius: var(--radius-xs, 4px);
  background: #fff;
  color: inherit;
  text-decoration: none;
  transition: background-color 0.15s ease, border-color 0.15s ease;
}
.event-links__item:hover {
  border-color: var(--teal, #087f78);
  background: rgba(8, 127, 120, 0.08);
}
.event-links__item:focus-visible {
  outline: 2px solid var(--teal, #087f78);
  outline-offset: 2px;
}
.event-links__year {
  flex-shrink: 0;
  padding: 1px 5px;
  border-radius: var(--radius-xs, 4px);
  background: rgba(8, 127, 120, 0.1);
  color: var(--teal-deep, #05635e);
  font-size: 11px;
  font-weight: 700;
  line-height: 1.5;
}
.event-links__body {
  display: grid;
  gap: 2px;
  min-width: 0;
}
.event-links__event-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--ink, #142f40);
  overflow-wrap: anywhere;
}
.event-links__meta,
.event-links__sub {
  color: var(--ink-soft, #3c5766);
  font-size: 10.5px;
  overflow-wrap: anywhere;
}
.event-links__sub code {
  font-family: var(--font-mono, "Cascadia Mono", Consolas, monospace);
  font-size: 10px;
  color: var(--teal-deep, #05635e);
}
.event-links__name {
  justify-self: start;
  padding: 2px 0;
  border: 0;
  background: transparent;
  color: var(--teal-deep, #05635e);
  font: inherit;
  font-size: 12px;
  font-weight: 700;
  text-decoration: underline;
  text-decoration-color: rgba(8, 127, 120, 0.45);
  text-underline-offset: 3px;
  cursor: pointer;
}
.event-links__name:hover {
  color: var(--teal, #087f78);
}
.event-links__name:focus-visible,
.event-links__retry:focus-visible {
  outline: 2px solid var(--teal, #087f78);
  outline-offset: 2px;
}
.event-links__retry {
  margin-left: 4px;
  padding: 0;
  border: 0;
  background: transparent;
  color: var(--teal-deep, #05635e);
  font: inherit;
  font-size: 11px;
  text-decoration: underline;
  cursor: pointer;
}
.event-links__note {
  color: var(--ink-muted, #6b7f8a);
  font-size: 10.5px;
  margin-top: -1px;
}
</style>
