<script setup>
import { computed } from 'vue'
import {
  EVENT_YEAR_BASIS_NOTE,
  sourceBlockLabel,
  summarizeEventProvenance
} from '../atlas/eventProvenance.js'

const props = defineProps({
  event: { type: Object, default: null },
  view: { type: String, default: 'history' }
})

const info = computed(() => summarizeEventProvenance(props.event, { view: props.view }))
</script>

<template>
  <section class="event-cite" :aria-label="view === 'diffs' ? '差异引用与说明' : '事件引用与出处'">
    <p class="event-cite__line">
      <span class="event-cite__label">{{ view === 'diffs' ? '差异引用' : '事件引用' }}</span>
      <a
        v-if="info.permalink"
        :href="info.permalink"
        class="event-cite__id"
        :title="info.title || info.id"
      >{{ info.id }}</a>
      <code v-else-if="info.id">{{ info.id }}</code>
      <span v-else class="event-cite__muted">{{ view === 'diffs' ? '缺少差异标识' : '缺少事件标识' }}</span>
      <span v-if="info.year" class="event-cite__year">· {{ info.year }} 年{{ view === 'diffs' ? '差异' : '快照' }}</span>
      <span v-if="view !== 'diffs'" class="event-cite__note">{{ EVENT_YEAR_BASIS_NOTE }}</span>
    </p>

    <p v-if="info.hasSource" class="event-cite__source">
      <span class="event-cite__label">{{ view === 'diffs' ? '差异说明' : '出处' }}</span>
      <template v-for="(part, index) in info.source.segments" :key="index">
        <template v-if="part.type === 'link'">
          <a
            :href="part.href"
            target="_blank"
            rel="noopener noreferrer nofollow"
            :title="part.officialHttp ? '原站 HTTP' : `打开 ${part.hostname}`"
          >{{ part.text }}</a><small v-if="part.officialHttp" class="event-cite__http">（原站 HTTP）</small>
        </template>
        <span v-else-if="part.type === 'blocked'" class="event-cite__blocked">{{ part.text }}<small>（{{ sourceBlockLabel(part.reason) }}）</small></span>
        <template v-else>{{ part.text }}</template>
      </template>
    </p>
    <p v-else class="event-cite__missing">出处待补充。</p>
  </section>
</template>

<style scoped>
.event-cite {
  display: grid;
  gap: 4px;
  margin: 0 0 12px;
  padding: 8px 10px;
  border: 1px solid rgba(20, 47, 64, 0.14);
  border-radius: 8px;
  background: rgba(255, 255, 255, 0.72);
  color: var(--ink, #142f40);
  font-size: 12px;
  line-height: 1.55;
}
.event-cite__line,
.event-cite__source {
  margin: 0;
  overflow-wrap: anywhere;
}
.event-cite__label {
  margin-right: 6px;
  color: #607a80;
  font-weight: 600;
}
.event-cite__id,
.event-cite__source a {
  color: var(--teal-deep, #05635e);
}
.event-cite__year {
  margin-left: 4px;
  color: #3c5766;
}
.event-cite__note,
.event-cite__http,
.event-cite__muted,
.event-cite__missing {
  color: #7a8f94;
  font-size: 11px;
}
.event-cite__note {
  margin-left: 4px;
}
.event-cite__blocked small {
  color: #7c4d0d;
}
</style>
