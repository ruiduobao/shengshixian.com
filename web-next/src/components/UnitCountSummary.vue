<script setup>
import { computed } from 'vue'
import { resolveUnitSummaryView, summarizeUnitFeatures, unitSummaryKey } from '../atlas/unitCategorySummary.js'

const props = defineProps({
  year: { type: [Number, String], required: true },
  level: { type: String, default: 'all' },
  scope: { type: String, default: 'all' },
  loading: { type: Boolean, default: false },
  error: { type: String, default: '' },
  compact: { type: Boolean, default: false },
  heading: { type: String, default: '单位统计' },
  showSpecial: { type: Boolean, default: true },
  data: { type: Object, default: null },
  features: { type: Array, default: null },
  shared: { type: Boolean, default: false }
})

const summaryKey = computed(() => props.shared
  ? unitSummaryKey({ year: props.year, level: props.level, scope: props.scope })
  : (Array.isArray(props.features)
    ? `local|${props.year ?? ''}|${props.level || 'all'}|${props.features.length}`
    : unitSummaryKey({ year: props.year, level: props.level, scope: props.scope })))
const view = computed(() => {
  if (props.shared && Array.isArray(props.features)) {
    if (props.loading) return { state: 'loading', summary: null, message: '统计读取中…' }
    if (props.error) return { state: 'error', summary: null, message: '统计暂不可用，请稍后重试。' }
    const expectedView = resolveUnitSummaryView({
      year: props.year,
      level: props.level,
      scope: props.scope,
      loading: false,
      error: '',
      data: props.data || undefined
    })
    if (expectedView.state !== 'ready' || !expectedView.summary) return expectedView
    const actual = summarizeUnitFeatures(props.features, { year: props.year, level: props.level })
    const expected = expectedView.summary
    if (actual.total !== expected.total
        || actual.normalCount !== expected.normalCount || actual.specialCount !== expected.specialCount) {
      return { state: 'unavailable', summary: null, message: '当前范围要素数量与统计口径不一致，暂不显示总数。' }
    }
    return expectedView
  }
  if (Array.isArray(props.features)) {
    if (props.loading) return { state: 'loading', summary: null, message: '统计读取中…' }
    if (props.error) return { state: 'error', summary: null, message: '统计暂不可用，请稍后重试。' }
    const summary = summarizeUnitFeatures(props.features, { year: props.year, level: props.level })
    if (summary.level === 'all') {
      return { state: 'ready', summary: {
        ok: true, kind: 'whole', year: Number(props.year), level: 'all', scope: 'local',
        levels: summary.levels, normalCount: summary.normalCount, specialCount: summary.specialCount,
        total: summary.total, categories: []
      }, message: '' }
    }
    return { state: 'ready', summary: {
      ok: true, kind: 'level', year: Number(props.year), level: summary.level, scope: 'local',
      label: summary.label, normalCount: summary.normalCount, specialCount: summary.specialCount,
      total: summary.total, categories: summary.categories || []
    }, message: '' }
  }
  return resolveUnitSummaryView({
    year: props.year,
    level: props.level,
    scope: props.scope,
    loading: props.loading,
    error: props.error,
    data: props.data || undefined
  })
})
</script>

<template>
  <section
    class="unit-summary"
    :class="{ 'unit-summary--compact': compact }"
    :data-summary-key="summaryKey"
    :data-state="view.state"
    aria-label="单位数量统计"
  >
    <header v-if="!compact && heading" class="unit-summary__head">
      <h3 class="unit-summary__title">{{ heading }}</h3>
      <span class="unit-summary__year">{{ view.summary?.year ?? year }} 年</span>
    </header>

    <p v-if="view.state === 'loading'" class="unit-summary__state" role="status">统计读取中…</p>
    <p v-else-if="view.state === 'error'" class="unit-summary__state unit-summary__state--error" role="alert">统计暂不可用，请稍后重试。</p>
    <p v-else-if="view.state === 'unavailable'" class="unit-summary__state unit-summary__state--empty" role="status">{{ view.message }}</p>

    <div v-else-if="view.summary.kind === 'maritime'" class="unit-summary__line" role="note">
      <span class="unit-summary__line-label">{{ view.summary.label }}</span>
      <strong class="unit-summary__line-count">{{ view.summary.segments }} 段</strong>
      <span class="unit-summary__line-note">单列，不计入行政单位</span>
    </div>

    <div v-else-if="view.summary.kind === 'whole'" class="unit-summary__whole">
      <p class="unit-summary__total">
        <span>{{ view.summary.year }} 年三级总单位数</span>
        <strong>{{ view.summary.normalCount.toLocaleString() }}</strong>
        <span>个</span>
      </p>
      <p class="unit-summary__hint">特殊面/载体按层级单列，不计入法定单位。</p>
      <div
        v-for="row in view.summary.levels"
        :key="row.level"
        class="unit-summary__level"
        :data-level="row.level"
      >
        <p class="unit-summary__level-line">
          <b>{{ row.label }}</b>：
          <span>总单位数</span>
          <strong>{{ row.normalCount.toLocaleString() }}</strong>
          <span>个</span>
          <span v-if="showSpecial && row.specialCount > 0" class="unit-summary__special">
            · 特殊面/载体 {{ row.specialCount.toLocaleString() }} 个（不计入法定单位）
          </span>
        </p>
        <ul v-if="row.categories.length" class="unit-summary__categories" :aria-label="`${row.label}分类数量`">
          <li v-for="item in row.categories" :key="item.label">
            <span>{{ item.label }}</span>
            <b>{{ item.count.toLocaleString() }}</b>
          </li>
        </ul>
      </div>
    </div>

    <div v-else class="unit-summary__single">
      <p class="unit-summary__total">
        <span>{{ view.summary.year }} 年{{ view.summary.label }}总单位数</span>
        <strong>{{ view.summary.normalCount.toLocaleString() }}</strong>
        <span>个</span>
      </p>
      <p v-if="showSpecial" class="unit-summary__special">
        特殊面/载体 {{ view.summary.specialCount.toLocaleString() }} 个（不计入法定单位）
      </p>
      <ul v-if="view.summary.categories.length" class="unit-summary__categories" :aria-label="`${view.summary.label}分类数量`">
        <li v-for="item in view.summary.categories" :key="item.label">
          <span>{{ item.label }}</span>
          <b>{{ item.count.toLocaleString() }}</b>
        </li>
      </ul>
      <p v-else class="unit-summary__empty-cat">该层暂无单位（法定单位 0 个）</p>
    </div>
  </section>
</template>

<style scoped>
.unit-summary {
  margin: 0;
  padding: 10px 12px;
  border: 1px solid var(--line, #dfe5e3);
  border-radius: var(--radius-control, 8px);
  background: var(--surface, #fff);
  color: var(--ink-soft, #33474f);
  font-family: var(--font-sans, system-ui, -apple-system, "Segoe UI", sans-serif);
  font-size: 12px;
  line-height: 1.55;
}
.unit-summary--compact { padding: 7px 9px; font-size: 11px; }
.unit-summary__head { display: flex; align-items: baseline; justify-content: space-between; gap: 8px; margin-bottom: 4px; }
.unit-summary__title { margin: 0; font-size: 12px; font-weight: 600; color: var(--ink-strong, #17313a); }
.unit-summary__year { color: var(--ink-muted, #6b7f8a); font-variant-numeric: tabular-nums; }
.unit-summary__state { margin: 0; color: var(--ink-muted, #6b7f8a); }
.unit-summary__state--error { color: #a33a2b; }
.unit-summary__total,
.unit-summary__level-line { margin: 0; }
.unit-summary__total { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px; color: var(--ink-strong, #17313a); }
.unit-summary__total strong { font-size: 15px; font-variant-numeric: tabular-nums; }
.unit-summary__hint { margin: 2px 0 4px; color: var(--ink-muted, #6b7f8a); font-size: 10px; }
.unit-summary__level { margin-top: 5px; padding-top: 5px; border-top: 1px dashed var(--line, #dfe5e3); }
.unit-summary__level-line strong { font-variant-numeric: tabular-nums; }
.unit-summary__special { color: var(--ink-muted, #6b7f8a); }
.unit-summary__categories { display: flex; flex-wrap: wrap; gap: 3px 10px; margin: 4px 0 0; padding: 0; list-style: none; }
.unit-summary__categories li { display: inline-flex; align-items: baseline; gap: 3px; white-space: nowrap; }
.unit-summary__categories b { color: var(--ink-strong, #17313a); font-variant-numeric: tabular-nums; }
.unit-summary__line { display: flex; flex-wrap: wrap; align-items: baseline; gap: 5px; }
.unit-summary__line-count { font-size: 14px; color: var(--ink-strong, #17313a); }
.unit-summary__line-note { color: var(--ink-muted, #6b7f8a); }
.unit-summary__empty-cat { margin: 4px 0 0; color: var(--ink-muted, #6b7f8a); }
</style>
