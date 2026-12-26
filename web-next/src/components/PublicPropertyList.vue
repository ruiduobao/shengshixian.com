<script setup>
import { computed } from 'vue'
import { publicPropertyRows } from '../atlas/publicProperties.js'

const props = defineProps({
  properties: { type: Object, default: null },
  label: { type: String, default: '公开属性' },
  showHeading: { type: Boolean, default: true },
  emptyText: { type: String, default: '暂无可展示的公开属性' }
})

const rows = computed(() => publicPropertyRows(props.properties))
</script>

<template>
  <section v-if="rows.length" class="public-properties" :aria-label="label">
    <h3 v-if="showHeading" class="public-properties__title">{{ label }}</h3>
    <dl class="public-properties__list">
      <div
        v-for="row in rows"
        :key="row.key"
        class="public-properties__row"
        :data-field="row.field"
      >
        <dt>{{ row.label }}</dt>
        <dd>{{ row.value }}</dd>
      </div>
    </dl>
  </section>
  <p v-else class="public-properties__empty">{{ emptyText }}</p>
</template>

<style scoped>
.public-properties {
  display: grid;
  gap: 8px;
  min-width: 0;
}
.public-properties__title {
  margin: 0;
  color: inherit;
  font-size: 12px;
  font-weight: 700;
  line-height: 1.4;
}
.public-properties__list {
  display: grid;
  gap: 1px;
  margin: 0;
  border: 1px solid rgba(20, 47, 64, 0.12);
  border-radius: 8px;
  overflow: hidden;
  background: rgba(20, 47, 64, 0.08);
}
.public-properties__row {
  display: grid;
  grid-template-columns: minmax(76px, 0.7fr) minmax(0, 1.8fr);
  gap: 10px;
  padding: 7px 10px;
  background: rgba(255, 255, 255, 0.9);
  font-size: 12px;
  line-height: 1.5;
}
.public-properties__row dt {
  color: #607a80;
  font-weight: 600;
}
.public-properties__row dd {
  margin: 0;
  min-width: 0;
  color: inherit;
  overflow-wrap: anywhere;
}
.public-properties__empty {
  margin: 0;
  color: #7a8f94;
  font-size: 12px;
  line-height: 1.5;
}
</style>
