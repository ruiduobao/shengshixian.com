<script setup>
import { computed } from 'vue'
import {
  revisionSourceBlockLabel,
  summarizeRevisionProvenance
} from '../atlas/revisionSource.js'

const props = defineProps({
  review: { type: Object, default: null },
  view: { type: String, default: 'history' }
})

const info = computed(() => summarizeRevisionProvenance(props.review, { view: props.view }))
</script>

<template>
  <span class="revision-source" :class="{ 'revision-source--missing': !info.hasSource }">
    <template v-if="info.hasSource">
      <template v-for="(part, index) in info.source.segments" :key="index">
        <a
          v-if="part.type === 'link'"
          :href="part.href"
          class="revision-source__link"
          target="_blank"
          rel="noopener noreferrer nofollow"
          :title="`打开公开来源 ${part.hostname}`"
        >{{ part.text }}</a>
        <span v-else-if="part.type === 'blocked'" class="revision-source__blocked">{{ part.text }}<small>（{{ revisionSourceBlockLabel(part.reason) }}）</small></span>
        <template v-else>{{ part.text }}</template>
      </template>
    </template>
    <span v-else class="revision-source__missing">{{ info.missingNote }}</span>
  </span>
</template>

<style scoped>
.revision-source {
  overflow-wrap: anywhere;
  word-break: break-word;
}
.revision-source__link {
  color: var(--rt-teal-deep, #05635e);
  text-decoration: underline;
  text-decoration-color: rgba(8, 127, 120, 0.45);
  text-underline-offset: 2px;
}
.revision-source__link:hover {
  color: var(--rt-teal, #087f78);
}
.revision-source__link:focus-visible {
  outline: 2px solid var(--rt-teal, #087f78);
  outline-offset: 2px;
}
.revision-source__blocked {
  color: #7c4d0d;
}
.revision-source__blocked small {
  font-size: 10.5px;
}
.revision-source__missing {
  color: var(--rt-muted, #7a8f94);
  font-style: italic;
}
</style>
