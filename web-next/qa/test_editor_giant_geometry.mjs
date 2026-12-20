import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import {
  MAX_EDITABLE_POSITIONS,
  cloneGeometry,
  createView,
  geometryStructureStats,
  geometryToPath,
  probeGeometryStructure
} from '../src/editor/useGeometry.js'

function closedCircleRing(positionCount, radius = 1) {
  assert.ok(positionCount >= 4)
  const ring = []
  const vertices = positionCount - 1
  for (let index = 0; index < vertices; index += 1) {
    const angle = (index / vertices) * Math.PI * 2
    ring.push([110 + Math.cos(angle) * radius, 30 + Math.sin(angle) * radius])
  }
  ring.push([ring[0][0], ring[0][1]])
  return ring
}

const SMALL_OUTER = [[0, 0], [4, 0], [4, 4], [0, 4], [0, 0]]
const SMALL_HOLE = [[1, 1], [3, 1], [2, 2], [1, 1]]
const SMALL_ISLAND = [[10, 0], [11, 0], [10, 1], [10, 0]]
const SMALL_MULTI_POLYGON = {
  type: 'MultiPolygon',
  coordinates: [[SMALL_OUTER, SMALL_HOLE], [SMALL_ISLAND]]
}

test('60k 点巨型几何零拷贝探测超限并保持精确结构计数', () => {
  const giant = {
    type: 'Polygon',
    coordinates: [closedCircleRing(60000)]
  }

  const probe = probeGeometryStructure(giant, MAX_EDITABLE_POSITIONS)

  assert.equal(MAX_EDITABLE_POSITIONS, 20000)
  assert.equal(probe.exceeded, true)
  assert.equal(probe.polygonCount, 1)
  assert.equal(probe.ringCount, 1)
  assert.equal(probe.holeCount, 0)
  assert.equal(probe.positionCount, 60000)
  assert.equal(probe.maxRingPositions, 60000)

  // 零拷贝探测只读取 ring.length，不遍历/复制 60000 个坐标。
  const lazyRing = new Proxy([], {
    get(_target, property) {
      if (property === 'length') return 60000
      if (typeof property === 'string' && /^\d+$/.test(property)) {
        throw new Error(`probe touched coordinate ${property}`)
      }
      return undefined
    }
  })
  const lazyProbe = probeGeometryStructure({ type: 'Polygon', coordinates: [lazyRing] })
  assert.equal(lazyProbe.exceeded, true)
  assert.equal(lazyProbe.positionCount, 60000)

  const atLimit = probeGeometryStructure({ type: 'Polygon', coordinates: [closedCircleRing(20000)] })
  const overLimit = probeGeometryStructure({ type: 'Polygon', coordinates: [closedCircleRing(20001)] })
  assert.equal(atLimit.exceeded, false)
  assert.equal(atLimit.positionCount, 20000)
  assert.equal(overLimit.exceeded, true)
  assert.equal(overLimit.positionCount, 20001)
})

test('正常小面保持完整原精度路径与原有统计结果，不触发降级', () => {
  const probe = probeGeometryStructure(SMALL_MULTI_POLYGON, MAX_EDITABLE_POSITIONS)
  assert.equal(probe.exceeded, false)
  assert.equal(probe.polygonCount, 2)
  assert.equal(probe.ringCount, 3)
  assert.equal(probe.holeCount, 1)
  assert.equal(probe.positionCount, 13)
  assert.equal(probe.maxRingPositions, 5)

  const stats = geometryStructureStats(SMALL_MULTI_POLYGON)
  assert.deepEqual(stats, {
    polygonCount: 2,
    ringCount: 3,
    holeCount: 1,
    positionCount: 13,
    vertexCount: 10,
    maxRingPositions: 5
  })

  const before = cloneGeometry(SMALL_MULTI_POLYGON)
  const view = createView(SMALL_MULTI_POLYGON, 1000, 620, 46)
  assert.ok(view)
  const path = geometryToPath(SMALL_MULTI_POLYGON, view)
  // 小面仍逐点生成完整 SVG path：13 个坐标命令 + 3 个环闭合命令，不做抽稀。
  assert.equal((path.match(/[ML]/g) || []).length, 13)
  assert.equal((path.match(/Z/g) || []).length, 3)
  assert.deepEqual(SMALL_MULTI_POLYGON, before)
})

test('AttributeEditor/EditorMap 接入超限降级提示且小面路径分支保持不变', async () => {
  const attributeEditor = await readFile(
    new URL('../src/editor/AttributeEditor.vue', import.meta.url),
    'utf8'
  )
  const editorMap = await readFile(
    new URL('../src/editor/EditorMap.vue', import.meta.url),
    'utf8'
  )

  assert.match(attributeEditor, /probeGeometryStructure/)
  assert.match(attributeEditor, /geometryOversized/)
  assert.match(attributeEditor, /已降级为只读属性查看/)
  assert.match(attributeEditor, /geometry-degraded-notice/)
  assert.match(attributeEditor, /data-testid="geometry-oversized-banner"/)
  assert.match(editorMap, /geometryOversized/)
  assert.match(editorMap, /data-testid="editor-map-degraded"/)
  assert.match(editorMap, /已跳过完整 SVG 路径与逐点统计/)
  assert.match(editorMap, /if \(geometryOversized\.value\) return null/)
  assert.match(editorMap, /geometryToPath\(props\.originalGeometry, view\.value\)/)
})
