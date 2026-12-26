<script setup>
/*
 * UiTable —— 语义化表格 + 小屏卡片化回落
 * 用法：
 *   <UiTable :columns="[{ key:'year', label:'年份' }, { key:'name', label:'名称' }]" :rows="rows" caption="年度清单">
 *     <template #cell-name="{ row }"><a :href="row.href">{{ row.name }}</a></template>
 *   </UiTable>
 *
 * 行为：
 * - 桌面为真实 <table>（thead/tbody/caption），列标题用 scope="col"。
 * - 窄容器（@container ≤ 640px）自动“卡片化”：每行变为一张卡，表头文字由
 *   data-label + CSS ::before 呈现，无需 JS 重排，也不改变 DOM 语义顺序。
 * - 若单元格需要自定义内容，用 #cell-<key> 插槽；否则直接渲染 row[key]。
 * - 行可点击时，请把主链接放在第一个单元格内（不要把 <tr> 做成按钮）。
 * - 空数据交给 UiState，不要在这渲染“暂无数据”的裸文本。
 */
import { useId } from 'vue'

const props = defineProps({
  columns: { type: Array, required: true },
  rows: { type: Array, default: () => [] },
  caption: { type: String, default: '' },
  rowKey: { type: [String, Function], default: 'id' },
  dense: { type: Boolean, default: false },
  striped: { type: Boolean, default: true },
  responsive: { type: Boolean, default: true },
  numericFrom: { type: Number, default: -1 }
})

const captionId = `ui-table-caption-${useId()}`

function keyOf(row, index, prop) {
  if (typeof prop === 'function') return prop(row, index)
  if (prop && row && typeof row === 'object' && prop in row) return row[prop]
  return index
}

// 数值列：优先用列上的 numeric 显式声明；否则用 numericFrom 起点（-1 表示不启用）。
function isNumeric(column, index) {
  if (typeof column.numeric === 'boolean') return column.numeric
  return props.numericFrom >= 0 && index >= props.numericFrom}
</script>

<template>
  <div class="ui-table-wrap" :class="{ 'ui-table-wrap--responsive': responsive }">
    <table class="ui-table" :class="{ 'ui-table--dense': dense, 'ui-table--striped': striped }">
      <caption v-if="caption" :id="captionId" class="ui-table__caption">{{ caption }}</caption>
      <thead>
        <tr>
          <th
            v-for="(column, index) in columns"
            :key="column.key"
            scope="col"
            :class="{ 'ui-table__num': isNumeric(column, index) }"
            :style="column.width ? { width: column.width } : undefined"
          >{{ column.label }}</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="(row, rowIndex) in rows" :key="keyOf(row, rowIndex, rowKey)">
          <td
            v-for="(column, colIndex) in columns"
            :key="column.key"
            :data-label="column.label"
            :class="{ 'ui-table__num': isNumeric(column, colIndex) }"
          >
            <slot :name="`cell-${column.key}`" :row="row" :value="row?.[column.key]" :index="rowIndex">
              {{ row?.[column.key] }}
            </slot>
          </td>
        </tr>
      </tbody>
    </table>
  </div>
</template>

<style scoped>
.ui-table-wrap {
  container-type: inline-size;
  min-width: 0;
  overflow-x: auto;
  border: var(--border-width) solid var(--color-border);
  border-radius: var(--radius-md);
  background: var(--color-surface-raised);
}

.ui-table {
  width: 100%;
  border-collapse: collapse;
  font-size: var(--text-sm);
  line-height: var(--leading-snug);
}

.ui-table__caption {
  caption-side: top;
  padding: var(--space-3) var(--space-4);
  border-bottom: var(--border-width) solid var(--color-border);
  color: var(--color-text-secondary);
  font-size: var(--text-xs);
  font-weight: var(--font-weight-semibold);
  letter-spacing: var(--tracking-wide);
  text-align: start;
}

.ui-table th,
.ui-table td {
  padding: 10px var(--space-4);
  text-align: start;
  vertical-align: top;
  border-bottom: var(--border-width) solid var(--color-border);
}

.ui-table--dense th,
.ui-table--dense td {
  padding: 6px 10px;
}

.ui-table thead th {
  position: sticky;
  top: 0;
  z-index: 1;
  background: var(--color-surface-sunken);
  color: var(--color-text-secondary);
  font-size: var(--text-xs);
  font-weight: var(--font-weight-semibold);
  letter-spacing: 0.02em;
  white-space: nowrap;
}

.ui-table tbody tr:last-child td {
  border-bottom: 0;
}

.ui-table--striped tbody tr:nth-child(even) {
  background: rgba(20, 47, 64, 0.02);
}

.ui-table tbody tr:hover {
  background: var(--color-accent-wash);
}

.ui-table__num {
  font-variant-numeric: tabular-nums;
  text-align: end;
}

/* 小屏卡片化：容器查询在组件内完成，避免页面再写 @media 断点。
   每行变成一张卡，列名以 ::before 生成，视觉上是“标签 : 值”，
   DOM 顺序仍是 td td td，读屏朗读的表格结构不变。 */
@container (max-width: 640px) {
  .ui-table-wrap--responsive {
    overflow-x: visible;
    border: 0;
    background: transparent;
    border-radius: 0;
  }

  .ui-table-wrap--responsive .ui-table,
  .ui-table-wrap--responsive .ui-table thead,
  .ui-table-wrap--responsive .ui-table tbody,
  .ui-table-wrap--responsive .ui-table tr,
  .ui-table-wrap--responsive .ui-table td {
    display: block;
    width: 100%;
  }

  .ui-table-wrap--responsive .ui-table thead {
    /* 视觉上隐藏表头，但保留给读屏（不要 display:none） */
    position: absolute;
    width: 1px;
    height: 1px;
    overflow: hidden;
    clip-path: inset(50%);
  }

  .ui-table-wrap--responsive .ui-table tr {
    margin-bottom: var(--space-2);
    padding: var(--space-2) var(--space-3);
    border: var(--border-width) solid var(--color-border);
    border-radius: var(--radius-md);
    background: var(--color-surface-raised);
  }

  .ui-table-wrap--responsive .ui-table--striped tbody tr:nth-child(even),
  .ui-table-wrap--responsive .ui-table tbody tr:hover {
    background: var(--color-surface-raised);
  }

  .ui-table-wrap--responsive .ui-table td {
    display: grid;
    grid-template-columns: minmax(84px, 34%) 1fr;
    gap: var(--space-3);
    padding: 6px 0;
    border-bottom: 1px dashed var(--color-border);
    text-align: start;
  }

  .ui-table-wrap--responsive .ui-table td:last-child {
    border-bottom: 0;
  }

  .ui-table-wrap--responsive .ui-table td::before {
    content: attr(data-label);
    color: var(--color-text-muted);
    font-size: var(--text-xs);
    font-weight: var(--font-weight-semibold);
  }

  .ui-table-wrap--responsive .ui-table__num {
    text-align: start;
  }

  .ui-table-wrap--responsive .ui-table td.ui-table__num {
    grid-template-columns: minmax(84px, 34%) 1fr;
  }
}

@media (forced-colors: active) {
  .ui-table-wrap {
    border-color: CanvasText;
  }

  .ui-table th,
  .ui-table td {
    border-color: CanvasText;
  }
}
</style>
