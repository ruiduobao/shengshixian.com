// validateChange 自测（从 src/editor/validateChange.js 迁出，避免进入浏览器生产包）。
// 运行：node --test qa/test_validate_change.mjs
// 16 项直接调用 + 7 项与 topology.applyOperation 的模块联调。
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { validateChange } from '../src/editor/validateChange.js';
import { applyOperation } from '../src/editor/topology.js';

const closed = (pts) => pts.concat([pts[0]]);
const sq = (id, pts) => ({
  type: 'Feature',
  properties: { featureId: id, name: id, year: 2024, level: 'county' },
  geometry: { type: 'Polygon', coordinates: [closed(pts)] },
});

// 基础图层：A、B 精确共边（x=2）；C 远离（测 bbox 筛选）；
// D、E 横向错开、纵向近似共边且带基线重叠带（E 底边 y=-3，D 顶边 y=-2.999，带宽 0.001）
const layer = () => [
  sq('A', [[0, 0], [2, 0], [2, 2], [0, 2]]),
  sq('B', [[2, 0], [4, 0], [4, 2], [2, 2]]),
  sq('C', [[10, 10], [12, 10], [12, 12], [10, 12]]),
  sq('D', [[0, -6], [4, -6], [4, -2.999], [0, -2.999]]),
  sq('E', [[0.5, -3], [4.5, -3], [4.5, -1.5], [0.5, -1.5]]),
];

const moveBoth = (to) => {
  const features = layer();
  for (const feature of [features[0], features[1]]) {
    const ring = feature.geometry.coordinates[0];
    for (let i = 0; i < ring.length; i += 1) {
      if (ring[i][0] === 2 && ring[i][1] === 0) ring[i] = [to[0], to[1]];
    }
  }
  return features;
};

const replacePoint = (feature, from, to) => {
  const ring = feature.geometry.coordinates[0];
  for (let i = 0; i < ring.length; i += 1) {
    if (ring[i][0] === from[0] && ring[i][1] === from[1]) ring[i] = to;
  }
};

const expectFail = (name, keyword, fn) => test(name, () => {
  assert.throws(fn, (error) => {
    assert.ok(error instanceof Error, `应抛出 Error，实际：${error}`);
    assert.ok(error.message.includes(keyword), `异常信息应包含“${keyword}”，实际：“${error.message}”`);
    return true;
  }, '应当抛出异常但通过了');
});

// —— 直接调用 validateChange（16 项）——

test('共边移位两侧同步更新 → 通过（不丢面积、无裂缝）', () => {
  validateChange(layer(), moveBoth([2.5, 0]), 'A', { type: 'move', from: [2, 0], to: [2.5, 0] });
});

expectFail('共边移位仅单侧更新 → 拒绝（面积丢失）', '面积', () => {
  const features = layer();
  replacePoint(features[0], [2, 0], [2.5, 0]);
  validateChange(layer(), features, 'A', { type: 'move', from: [2, 0], to: [2.5, 0] });
});

expectFail('共边两侧反向移动 → 拒绝（总面积改变）', '面积', () => {
  const features = layer();
  replacePoint(features[0], [2, 0], [2.5, 0]);
  replacePoint(features[1], [2, 0], [1.5, 0]);
  validateChange(layer(), features, 'A', { type: 'move', from: [2, 0], to: [2.5, 0] });
});

expectFail('拖出尖角自交 → 拒绝（自交或环交叉）', '自交', () => {
  const features = layer();
  replacePoint(features[0], [0, 0], [2, 1]);
  validateChange(layer(), features, 'A', { type: 'move', from: [0, 0], to: [2, 1] });
});

expectFail('坐标超出经纬度范围 → 拒绝', '经纬度', () => {
  const features = layer();
  replacePoint(features[0], [0, 0], [200, 0]);
  validateChange(layer(), features, 'A', { type: 'move', from: [0, 0], to: [200, 0] });
});

expectFail('环出现连续重复点 → 拒绝（退化）', '退化', () => {
  const features = layer();
  replacePoint(features[0], [2, 0], [0, 0]);
  replacePoint(features[1], [2, 0], [0, 0]);
  validateChange(layer(), features, 'A', { type: 'move', from: [2, 0], to: [0, 0] });
});

const holed = () => ({
  type: 'Feature',
  properties: { featureId: 'F', name: 'F', year: 2024, level: 'county' },
  geometry: {
    type: 'Polygon',
    coordinates: [
      closed([[0, 0], [6, 0], [6, 6], [0, 6]]),
      closed([[2, 2], [4, 2], [4, 4], [2, 4]]),
    ],
  },
});

test('外边界调整且孔洞保留 → 通过', () => {
  const after = [holed()];
  replacePoint(after[0], [0, 0], [-1, 0]);
  validateChange([holed()], after, 'F', { type: 'move', from: [0, 0], to: [-1, 0] });
});

expectFail('孔洞被删除 → 拒绝（孔洞数量守恒）', '孔洞', () => {
  const after = [holed()];
  after[0].geometry.coordinates = [after[0].geometry.coordinates[0]];
  replacePoint(after[0], [0, 0], [-1, 0]);
  validateChange([holed()], after, 'F', { type: 'move', from: [0, 0], to: [-1, 0] });
});

expectFail('远处要素被篡改 → 拒绝（超出操作范围）', '超出', () => {
  const features = layer();
  features[2].geometry.coordinates = [closed([[10, 10], [13, 10], [13, 12], [10, 12]])];
  validateChange(layer(), features, 'A', { type: 'move', from: [2, 0], to: [2.5, 0] });
});

test('真外边界自由调整 → 通过（层内既有基线重叠不受影响）', () => {
  const features = layer();
  replacePoint(features[0], [0, 0], [-1, 0]);
  validateChange(layer(), features, 'A', { type: 'move', from: [0, 0], to: [-1, 0] });
});

test('拆分覆盖等价 → 通过', () => {
  const before = [sq('A', [[0, 0], [2, 0], [2, 2], [0, 2]])];
  const after = [
    sq('A', [[0, 0], [1, 0], [1, 2], [0, 2]]),
    { ...sq('B', [[1, 0], [2, 0], [2, 2], [1, 2]]), properties: { featureId: 'new:x', name: 'B', year: 2024, level: 'county' } },
  ];
  validateChange(before, after, 'A', { type: 'split', line: [[1, -1], [1, 3]], newId: 'new:x' });
});

expectFail('拆分覆盖不等价 → 拒绝', '拆分', () => {
  const before = [sq('A', [[0, 0], [2, 0], [2, 2], [0, 2]])];
  const after = [
    sq('A', [[0, 0], [0.5, 0], [0.5, 2], [0, 2]]),
    { ...sq('B', [[1, 0], [2, 0], [2, 2], [1, 2]]), properties: { featureId: 'new:x', name: 'B', year: 2024, level: 'county' } },
  ];
  validateChange(before, after, 'A', { type: 'split', line: [[1, -1], [1, 3]], newId: 'new:x' });
});

expectFail('近似边单侧大幅拖入邻区 → 拒绝（新增重叠）', '重叠', () => {
  const features = layer();
  replacePoint(features[4], [0.5, -3], [1.5, -4]);
  validateChange(layer(), features, 'E', { type: 'move', from: [0.5, -3], to: [1.5, -4] });
});

expectFail('近似边单侧拖离超过基线误差带 → 拒绝（撕出新裂缝）', '裂缝', () => {
  const features = layer();
  replacePoint(features[4], [0.5, -3], [0.5, -2.99]);
  validateChange(layer(), features, 'E', { type: 'move', from: [0.5, -3], to: [0.5, -2.99] });
});

test('近似边在基线误差带内微调（只削减既有重叠）→ 通过', () => {
  const features = layer();
  replacePoint(features[4], [0.5, -3], [0.5, -2.9995]);
  validateChange(layer(), features, 'E', { type: 'move', from: [0.5, -3], to: [0.5, -2.9995] });
});

test('精确共享节点正常移位（层内含基线重叠对）→ 通过', () => {
  validateChange(layer(), moveBoth([2.3, 0]), 'A', { type: 'move', from: [2, 0], to: [2.3, 0] });
});

// —— 与 topology.applyOperation 的模块联调（7 项）——
// 四方格图层：中心节点 (2,0) 被四个面完整共享（requireShared 允许编辑）；
// E 远离变化区（bbox 筛选应跳过）。requireShared 需要所有相连边被邻面完整覆盖。
const grid = (pentagonA) => [
  sq('A', pentagonA ? [[0, 0], [2, 0], [2, 2], [1, 3], [0, 2]] : [[0, 0], [2, 0], [2, 2], [0, 2]]),
  sq('B', [[2, 0], [4, 0], [4, 2], [2, 2]]),
  sq('C', [[0, -2], [2, -2], [2, 0], [0, 0]]),
  sq('D', [[2, -2], [4, -2], [4, 0], [2, 0]]),
  sq('E', [[10, 10], [12, 10], [12, 12], [10, 12]]),
];

test('联调：applyOperation(move) 四面共享中心节点 → 通过且四侧同步', () => {
  const next = applyOperation(grid(), 'A', { type: 'move', from: [2, 0], to: [2.5, 0] });
  for (const id of ['B', 'C', 'D']) {
    const ring = next.find((f) => f.properties.featureId === id).geometry.coordinates[0];
    assert.ok(ring.some((p) => p[0] === 2.5 && p[1] === 0), `邻区 ${id} 未同步更新`);
  }
});

test('联调：applyOperation(insert) 完整共享边上插点 → 通过', () => {
  const next = applyOperation(grid(), 'A', { type: 'insert', edge: [[2, 0], [2, 2]], point: [2, 1] });
  for (const id of ['A', 'B']) {
    const ring = next.find((f) => f.properties.featureId === id).geometry.coordinates[0];
    assert.ok(ring.some((p) => p[0] === 2 && p[1] === 1), `插入点未生效（${id}）`);
  }
});

expectFail('联调：applyOperation(delete) 四面共享中心节点 → 拒绝（面积改变）', '面积', () => {
  applyOperation(grid(), 'A', { type: 'delete', from: [2, 0] });
});

test('联调：applyOperation(split) 整面拆分 → 通过且产出两要素', () => {
  const next = applyOperation(grid(), 'A', {
    type: 'split', line: [[1, -1], [1, 3]], name: '新区', code: 'XQ',
    newId: 'new:aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa',
  });
  const ids = next.map((f) => f.properties.featureId);
  assert.ok(ids.includes('new:aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'), '拆分新要素缺失');
});

expectFail('联调：applyOperation(split) 拆分线不贯穿 → 拒绝', '拆分', () => {
  applyOperation(grid(), 'A', {
    type: 'split', line: [[0.5, 0.5], [1.5, 1.5]], name: '新区', code: 'XQ',
    newId: 'new:aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa',
  });
});

expectFail('联调：applyOperation(move) 拖出尖角 → 拒绝（自交）', '自交', () => {
  applyOperation(grid(true), 'A', { type: 'move', from: [2, 0], to: [3, 3] });
});

expectFail('联调：applyOperation(move) 未共享外缘节点 → 上游拒绝（requireShared）', '无法编辑', () => {
  applyOperation(grid(), 'A', { type: 'move', from: [0, 0], to: [-1, 0] });
});
