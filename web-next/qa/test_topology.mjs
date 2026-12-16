import { test } from 'node:test';
import assert from 'node:assert/strict';
import { applyOperation, neighbors } from '../src/editor/topology.js';
import { replay } from '../cloud/topology-core.mjs';
import { splitFeature } from '../src/editor/splitFeature.js';

const feature = (id, coordinates, type = 'Polygon') => ({
  type: 'Feature', properties: { featureId: id, name: id, code: id, version: 1, year: 2024, level: 'county' },
  geometry: { type, coordinates },
});
const square = (id, x0, y0, x1, y1) => feature(id, [[[x0, y0], [x1, y0], [x1, y1], [x0, y1], [x0, y0]]]);
const pair = () => [square('a', 0, 0, 1, 1), square('b', 1, 0, 2, 1), square('c', 4, 0, 5, 1)];
const pairWithNode = () => {
  const input = pair();
  input[0].geometry.coordinates[0].splice(2, 0, [1, 0.5]);
  input[1].geometry.coordinates[0].splice(4, 0, [1, 0.5]);
  return input;
};
const byId = (features, id) => {
  const result = features.find(f => f.properties.featureId === id);
  assert.ok(result, `missing feature ${id}`);
  return result;
};
const rings = f => f.geometry.type === 'Polygon' ? f.geometry.coordinates : f.geometry.coordinates.flat();
const hasPoint = (f, point) => rings(f).some(r => r.some(p => p[0] === point[0] && p[1] === point[1]));
const closed = f => rings(f).forEach(r => assert.deepEqual(r[0], r.at(-1)));
const ringArea = r => Math.abs(r.slice(0, -1).reduce((sum, p, i) => sum + p[0] * r[i + 1][1] - r[i + 1][0] * p[1], 0)) / 2;
const area = f => {
  const polygons = f.geometry.type === 'Polygon' ? [f.geometry.coordinates] : f.geometry.coordinates;
  return polygons.reduce((sum, polygon) => sum + ringArea(polygon[0]) - polygon.slice(1).reduce((s, r) => s + ringArea(r), 0), 0);
};

test('共享顶点拖动同步邻区、闭环且不修改输入', () => {
  const input = pairWithNode(), before = structuredClone(input);
  assert.deepEqual([...neighbors(input, 'a')].sort(), ['b']);
  const result = applyOperation(input, 'a', { type: 'move', from: [1, 0.5], to: [1.2, 0.5] });
  assert.ok(Array.isArray(result));
  assert.equal(result.length, 3);
  for (const id of ['a', 'b']) {
    assert.ok(hasPoint(byId(result, id), [1.2, 0.5]));
    assert.ok(!hasPoint(byId(result, id), [1, 0.5]));
    closed(byId(result, id));
  }
  assert.deepEqual(byId(result, 'c'), byId(before, 'c'));
  assert.deepEqual(input, before);
});

test('反向共享边插点并从另一侧删除，恢复原有形状', () => {
  const input = pair(), original = structuredClone(input);
  const inserted = applyOperation(input, 'a', { type: 'insert', edge: [[1, 1], [1, 0]], point: [1, 0.5] });
  for (const id of ['a', 'b']) assert.ok(hasPoint(byId(inserted, id), [1, 0.5]));
  const deleted = applyOperation(inserted, 'b', { type: 'delete', from: [1, 0.5] });
  for (const id of ['a', 'b']) {
    assert.ok(!hasPoint(byId(deleted, id), [1, 0.5]));
    closed(byId(deleted, id));
    assert.equal(area(byId(deleted, id)), area(byId(original, id)));
  }
  assert.deepEqual(input, original);
});

test('三岔共享顶点拖动同步三个面，点接触不算共享边', () => {
  const input = [
    feature('a', [[[0, 0], [4, 0], [2, 1], [0, 0]]]),
    feature('b', [[[4, 0], [2, 4], [2, 1], [4, 0]]]),
    feature('c', [[[2, 4], [0, 0], [2, 1], [2, 4]]]),
    square('d', 4, -1, 5, 0),
  ];
  assert.deepEqual([...neighbors(input, 'a')].sort(), ['b', 'c']);
  const output = applyOperation(input, 'a', { type: 'move', from: [2, 1], to: [2.1, 1.1] });
  for (const id of ['a', 'b', 'c']) {
    assert.ok(hasPoint(byId(output, id), [2.1, 1.1]));
    assert.ok(!hasPoint(byId(output, id), [2, 1]));
    closed(byId(output, id));
  }
  assert.deepEqual(byId(output, 'd'), byId(input, 'd'));
});

test('孔洞边界和多面岛屿操作保留其余环与岛', () => {
  const outer = [[0, 0], [6, 0], [6, 6], [0, 6], [0, 0]];
  const hole = [[2, 2], [2, 4], [4, 4], [4, 2], [2, 2]];
  const island = [[8, 0], [9, 0], [9, 1], [8, 1], [8, 0]];
  const input = [feature('a', [[outer, hole], [island]], 'MultiPolygon'), square('b', 2, 2, 4, 4)];
  assert.deepEqual([...neighbors(input, 'a')], ['b']);
  const output = applyOperation(input, 'a', { type: 'insert', edge: [[2, 2], [2, 4]], point: [2, 3] });
  for (const id of ['a', 'b']) { assert.ok(hasPoint(byId(output, id), [2, 3])); closed(byId(output, id)); }
  assert.deepEqual(byId(output, 'a').geometry.coordinates[1], input[0].geometry.coordinates[1]);
  assert.equal(area(byId(output, 'a')), area(input[0]));
});

test('拒绝外缘节点、外缘边及未完全共享的节点', () => {
  const input = pair(), before = structuredClone(input);
  for (const op of [
    { type: 'move', from: [1, 1], to: [1.1, 1] },
    { type: 'delete', from: [1, 1] },
    { type: 'insert', edge: [[0, 0], [1, 0]], point: [0.5, 0] },
  ]) assert.throws(() => applyOperation(input, 'a', op), /共享/);
  assert.deepEqual(input, before);
});

test('拒绝产生重叠或自交的操作且输入不变', () => {
  for (const [input, op] of [
    [pairWithNode(), { type: 'move', from: [1, 0.5], to: [2.5, 0.5] }],
    [pairWithNode(), { type: 'move', from: [1, 0.5], to: [0.5, 2] }],
  ]) {
    const before = structuredClone(input);
    assert.throws(() => applyOperation(input, 'a', op), /自交|环交叉|重叠|退化/);
    assert.deepEqual(input, before);
  }
});

test('拆分保留总面积、生成指定标识并保留无关面', () => {
  const input = [square('a', 0, 0, 4, 4), square('b', 8, 0, 9, 1)];
  const before = structuredClone(input), newId = 'new:123e4567-e89b-42d3-a456-426614174000';
  const output = applyOperation(input, 'a', { type: 'split', line: [[2, -1], [2, 5]], name: '新区', code: '123456', newId });
  assert.equal(output.length, 3);
  const oldPart = byId(output, 'a'), newPart = byId(output, newId);
  assert.equal(newPart.properties.name, '新区');
  assert.equal(newPart.properties.code, '123456');
  assert.ok(area(oldPart) > 0 && area(newPart) > 0);
  assert.ok(Math.abs(area(oldPart) + area(newPart) - area(input[0])) < 1e-9);
  closed(oldPart); closed(newPart);
  assert.deepEqual(byId(output, 'b'), input[1]);
  assert.deepEqual(input, before);
});

test('空代码拆分可直接执行和重放，非空代码必须合法且不重复', () => {
  const input = [square('a', 0, 0, 4, 4), square('b', 8, 0, 9, 1)];
  input[0].properties.code = '';
  input[1].properties.code = 'EXISTING_1';
  const before = structuredClone(input);
  const newId = 'new:123e4567-e89b-42d3-a456-426614174000';
  const op = { type: 'split', line: [[2, -1], [2, 5]], name: '新区', code: '', newId };
  const direct = applyOperation(input, 'a', op);
  assert.equal(byId(direct, newId).properties.code, '');
  assert.ok(Math.abs(area(byId(direct, 'a')) + area(byId(direct, newId)) - area(input[0])) < 1e-9);
  const result = replay({ features: input, selectedId: 'a', ops: [op], versions: { a: 1 } });
  const created = result.changes.find(change => change.id === newId);
  assert.equal(created.before, null);
  assert.equal(created.after.properties.code, '');
  assert.equal(created.after.properties.version, 1);
  for (const code of ['bad code', '代码', 'x'.repeat(65)]) {
    const invalid = { ...op, code };
    assert.throws(() => splitFeature(input[0], invalid));
    assert.throws(() => applyOperation(input, 'a', invalid));
    assert.throws(() => replay({ features: input, selectedId: 'a', ops: [invalid], versions: { a: 1 } }));
  }
  assert.throws(() => replay({ features: input, selectedId: 'a', ops: [{ ...op, code: 'EXISTING_1' }], versions: { a: 1 } }), /重复/);
  assert.deepEqual(input, before);
});

test('云端重放接受匹配版本', () => {
  const input = pairWithNode(), before = structuredClone(input);
  const ops = [{ type: 'move', from: [1, 0.5], to: [1.2, 0.5] }];
  const result = replay({ features: input, selectedId: 'a', ops, versions: { a: 1, b: 1 } });
  assert.deepEqual(result.changes.map(change => change.id).sort(), ['a', 'b']);
  for (const change of result.changes) assert.equal(change.after.properties.version, 2);
  assert.deepEqual(input, before);
});

test('云端重放拒绝邻区的过期版本', () => {
  const input = pairWithNode(), before = structuredClone(input);
  const ops = [{ type: 'move', from: [1, 0.5], to: [1.2, 0.5] }];
  assert.throws(() => replay({ features: input, selectedId: 'a', ops, versions: { a: 1, b: 0 } }), /version|conflict|版本|冲突/i);
  assert.deepEqual(input, before);
});
