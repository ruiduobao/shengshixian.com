<script setup>
import { computed } from 'vue'
import { splitApprovedHistoricalDoi } from './doi-display.js'
import { publicTimeDisplay } from './public-threads.js'

const props = defineProps({
  item: { type: Object, required: true }
})

const bodySegments = computed(() => splitApprovedHistoricalDoi(props.item?.body))
const timeInfo = computed(() => publicTimeDisplay(props.item))
</script>

<template>
  <li class="public-clue-card" :class="{ 'public-clue-card--reply': item.depth > 0 }" :data-depth="item.depth">
    <div class="public-clue-card__head">
      <strong class="public-clue-card__author">{{ item.author || '匿名' }}</strong>
      <time
        v-if="timeInfo.text"
        class="public-clue-card__time"
        :datetime="timeInfo.datetime || undefined"
      >{{ timeInfo.text }}</time>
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

<style scoped>
/*
 * 公开线程卡片样式归属递归子组件本身：Vue scoped 样式不会穿过组件边界
 * 作用于子组件内部节点，放在父视图（Clues.vue）只能命中根卡片。
 * 这里同时覆盖根卡与任意深度回复，并把 DOI/长链接约束在卡片宽度内。
 */
.public-clue-card {
  min-width: 0;
  padding: 14px 16px;
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  background: var(--paper-raised);
}

.public-clue-card--reply {
  background: transparent;
}

.public-clue-card__head {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  justify-content: space-between;
  gap: 6px 12px;
}

.public-clue-card__author {
  min-width: 0;
  color: var(--ink);
  font-size: 14px;
  overflow-wrap: anywhere;
}

.public-clue-card__time,
.public-clue-card__meta,
.public-clue-card__parent {
  color: var(--ink-muted);
  font-size: 12.5px;
  line-height: 1.7;
  overflow-wrap: anywhere;
  white-space: pre-wrap;
}

.public-clue-card__body {
  min-width: 0;
  margin-top: 8px;
  color: var(--ink);
  font-size: 14px;
  line-height: 1.8;
  overflow-wrap: anywhere;
  white-space: pre-wrap;
}

.public-clue-card__parent,
.public-clue-card__meta {
  margin-top: 6px;
}

.public-clue-doi-link {
  overflow-wrap: anywhere;
  word-break: break-all;
}

.public-clue-replies {
  min-width: 0;
  margin: 12px 0 0;
  padding: 0 0 0 16px;
  border-left: 2px solid var(--line);
}

.public-clue-replies__summary {
  padding: 2px 0;
  color: var(--ink-muted);
  font-size: 12.5px;
  line-height: 1.7;
  cursor: pointer;
  user-select: none;
}

.public-clue-reply-list {
  min-width: 0;
  display: grid;
  gap: 10px;
  margin: 10px 0 0;
  padding: 0;
  list-style: none;
}

/* 触控区规则置于基础 summary 样式之后，移动端覆盖 padding/line-height；
   保留原生 list-item 折叠标记、键盘与焦点，大字号随行高自然扩展。 */
@media (max-width: 720px) {
  .public-clue-replies__summary {
    min-height: 44px;
    padding: 11px 0;
    line-height: 1.7;
    box-sizing: border-box;
  }
}
</style>
