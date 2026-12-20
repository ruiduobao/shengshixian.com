<script setup>
import { computed } from 'vue'
import { splitApprovedHistoricalDoi } from './doi-display.js'

const props = defineProps({
  item: { type: Object, required: true }
})

const bodySegments = computed(() => splitApprovedHistoricalDoi(props.item?.body))
</script>

<template>
  <li class="public-clue-card" :class="{ 'public-clue-card--reply': item.depth > 0 }" :data-depth="item.depth">
    <div class="public-clue-card__head">
      <strong class="public-clue-card__author">{{ item.author || '匿名' }}</strong>
      <span v-if="item.time" class="public-clue-card__time">{{ item.time }}</span>
    </div>
    <p class="public-clue-card__body">
      <template v-for="(segment, index) in bodySegments" :key="index">
        <a
          v-if="segment.type === 'link'"
          class="public-clue-doi-link"
          :href="segment.href"
          target="_blank"
          rel="noopener noreferrer"
        >{{ segment.label }}</a>
        <template v-else>{{ segment.text }}</template>
      </template>
    </p>
    <p v-if="item.source" class="public-clue-card__meta">来源：{{ item.source }}</p>
    <details v-if="item.replies && item.replies.length" class="public-clue-replies">
      <summary class="public-clue-replies__summary">{{ item.replyCount }} 条回复</summary>
      <ul class="public-clue-reply-list">
        <PublicClueThread v-for="reply in item.replies" :key="reply.sourceKey" :item="reply" />
      </ul>
    </details>
  </li>
</template>
