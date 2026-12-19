<script setup>
defineProps({
  item: { type: Object, required: true }
})
</script>

<template>
  <li class="public-clue-card" :class="{ 'public-clue-card--reply': item.depth > 0 }" :data-depth="item.depth">
    <div class="public-clue-card__head">
      <strong class="public-clue-card__author">{{ item.author || '匿名' }}</strong>
      <span v-if="item.time" class="public-clue-card__time">{{ item.time }}</span>
    </div>
    <p class="public-clue-card__body">{{ item.body }}</p>
    <p v-if="item.source" class="public-clue-card__meta">来源：{{ item.source }}</p>
    <details v-if="item.replies && item.replies.length" class="public-clue-replies">
      <summary class="public-clue-replies__summary">{{ item.replyCount }} 条回复</summary>
      <ul class="public-clue-reply-list">
        <PublicClueThread v-for="reply in item.replies" :key="reply.sourceKey" :item="reply" />
      </ul>
    </details>
  </li>
</template>
