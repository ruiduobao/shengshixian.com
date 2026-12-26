<script setup>
/*
 * 几何对照（修订前 / 修订后）。仅当任一侧能解析出几何时渲染。
 *
 * 复用 src/review/geometry.js 的纯函数：解析、统计、投影与抽稀。
 * 安全性：所有坐标只进入 SVG path 数值，不接受任何字符串拼接成 URL/HTML；
 * 解析失败即降级为文本摘要（由 ModerationValueView 承担）。
 */
import { computed } from 'vue'
import { compareGeometryShapes, formatBBox, parseGeometryValue } from './geometry.js'
import { formatCount } from './moderationFormat.js'

const props = defineProps({
  before: { type: Object, default: null },
  after: { type: Object, default: null }
})

function shapeOf(value) {
  if (!value) return null
  if (value.kind === 'object') return parseGeometryValue(value.value)
  if (value.kind === 'text' || value.kind === 'scalar') return parseGeometryValue(value.text)
  return null
}

const comparison = computed(() => compareGeometryShapes(shapeOf(props.before), shapeOf(props.after)))

const hasAny = computed(() => {
  const c = comparison.value
  return Boolean(c && (c.oldStats || c.newStats))
})

const ariaLabel = computed(() => {
  const c = comparison.value
  if (!c) return '修订前后几何对照'
  const oldText = c.oldStats ? c.oldStats.kindLabel : '无'
  const newText = c.newStats ? c.newStats.kindLabel : '无'
  return `修订前后几何对照：修订前 ${oldText}，修订后 ${newText}`
})
</script>

<template>
  <section v-if="hasAny" class="mgeo" aria-label="几何对照">
    <header class="mgeo__head">
      <h3 class="mgeo__title">几何对照</h3>
      <div class="mgeo__legend" aria-hidden="true">
        <span class="mgeo__legend-item"><span class="mgeo__swatch is-old" />修订前</span>
        <span class="mgeo__legend-item"><span class="mgeo__swatch is-new" />修订后</span>
      </div>
    </header>

    <div v-if="comparison.hasDrawable" class="mgeo__canvas">
      <svg
        class="mgeo__svg"
        :viewBox="comparison.viewBox"
        preserveAspectRatio="xMidYMid meet"
        role="img"
        :aria-label="ariaLabel"
      >
        <g class="mgeo__group mgeo__old" aria-hidden="true">
          <path
            v-for="(d, i) in comparison.old.polygons"
            :key="`op-${i}`"
            class="mgeo__fill"
            :d="d"
            fill-rule="evenodd"
            vector-effect="non-scaling-stroke"
          />
          <path
            v-for="(d, i) in comparison.old.lines"
            :key="`ol-${i}`"
            class="mgeo__stroke"
            :d="d"
            vector-effect="non-scaling-stroke"
          />
          <circle
            v-for="(p, i) in comparison.old.points"
            :key="`oc-${i}`"
            class="mgeo__point is-old"
            :cx="p[0]"
            :cy="p[1]"
            r="3.4"
            vector-effect="non-scaling-stroke"
          />
        </g>
        <g class="mgeo__group mgeo__new" aria-hidden="true">
          <path
            v-for="(d, i) in comparison.new.polygons"
            :key="`np-${i}`"
            class="mgeo__fill"
            :d="d"
            fill-rule="evenodd"
            vector-effect="non-scaling-stroke"
          />
          <path
            v-for="(d, i) in comparison.new.lines"
            :key="`nl-${i}`"
            class="mgeo__stroke"
            :d="d"
            vector-effect="non-scaling-stroke"
          />
          <circle
            v-for="(p, i) in comparison.new.points"
            :key="`nc-${i}`"
            class="mgeo__point is-new"
            :cx="p[0]"
            :cy="p[1]"
            r="2.6"
            vector-effect="non-scaling-stroke"
          />
        </g>
      </svg>
    </div>
    <p v-else class="mgeo__empty">两侧几何都没有可绘制的顶点，仅能核对统计信息。</p>

    <dl class="mgeo__stats">
      <div class="mgeo__stat">
        <dt>修订前</dt>
        <dd>
          <template v-if="comparison.oldStats">
            {{ comparison.oldStats.kindLabel }} · 顶点 {{ formatCount(comparison.oldStats.vertexCount) }}
            · 外包框 {{ formatBBox(comparison.oldStats.bbox) }}
          </template>
          <template v-else>未提供</template>
        </dd>
      </div>
      <div class="mgeo__stat">
        <dt>修订后</dt>
        <dd>
          <template v-if="comparison.newStats">
            {{ comparison.newStats.kindLabel }} · 顶点 {{ formatCount(comparison.newStats.vertexCount) }}
            · 外包框 {{ formatBBox(comparison.newStats.bbox) }}
          </template>
          <template v-else>未提供</template>
        </dd>
      </div>
    </dl>
    <p v-if="comparison.sampled" class="mgeo__note">顶点较多，图形已抽稀显示；统计数字仍按完整几何计算。</p>
  </section>
</template>

<style scoped>
.mgeo {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  padding: var(--space-3);
  border: var(--border-width) solid var(--color-border-strong);
  border-radius: var(--radius-sm);
  background: var(--color-surface-sunken);
}

.mgeo__head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
}

.mgeo__title {
  font-size: var(--text-sm);
  font-weight: var(--font-weight-semibold);
}

.mgeo__legend {
  display: flex;
  gap: var(--space-3);
  font-size: var(--text-2xs);
  color: var(--color-text-muted);
}

.mgeo__legend-item {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.mgeo__swatch {
  width: 14px;
  height: 3px;
  border-radius: 2px;
}

.mgeo__swatch.is-old {
  background: var(--state-danger-line);
}

.mgeo__swatch.is-new {
  background: var(--color-accent);
}

.mgeo__canvas {
  border: var(--border-width) solid var(--color-border);
  border-radius: var(--radius-xs);
  background: var(--color-surface-raised);
  overflow: hidden;
}

.mgeo__svg {
  display: block;
  width: 100%;
  height: auto;
  aspect-ratio: 3 / 2;
}

.mgeo__old .mgeo__fill {
  fill: rgba(155, 59, 46, 0.1);
  stroke: var(--state-danger-line);
  stroke-width: 1.4;
  stroke-dasharray: 5 3;
}

.mgeo__new .mgeo__fill {
  fill: rgba(8, 127, 120, 0.14);
  stroke: var(--color-accent);
  stroke-width: 1.4;
}

.mgeo__stroke {
  fill: none;
  stroke-width: 1.4;
}

.mgeo__old .mgeo__stroke {
  stroke: var(--state-danger-line);
  stroke-dasharray: 5 3;
}

.mgeo__new .mgeo__stroke {
  stroke: var(--color-accent);
}

.mgeo__point.is-old {
  fill: var(--state-danger-line);
}

.mgeo__point.is-new {
  fill: var(--color-accent);
}

.mgeo__empty,
.mgeo__note {
  margin: 0;
  font-size: var(--text-2xs);
  color: var(--color-text-muted);
  line-height: var(--leading-snug);
}

.mgeo__stats {
  display: grid;
  gap: var(--space-1);
  margin: 0;
}

.mgeo__stat {
  display: grid;
  grid-template-columns: 4.5em 1fr;
  gap: var(--space-2);
  font-size: var(--text-xs);
}

.mgeo__stat dt {
  color: var(--color-text-muted);
  font-weight: var(--font-weight-semibold);
}

.mgeo__stat dd {
  margin: 0;
  color: var(--color-text-secondary);
  overflow-wrap: anywhere;
}

@media (forced-colors: active) {
  .mgeo__old .mgeo__fill,
  .mgeo__old .mgeo__stroke {
    stroke: GrayText;
  }

  .mgeo__new .mgeo__fill,
  .mgeo__new .mgeo__stroke {
    stroke: Highlight;
  }
}
</style>
