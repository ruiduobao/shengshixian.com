const assert = require('node:assert/strict');
const test = require('node:test');
const { createReviewStore, REVIEW_CONTEXT, STORAGE_KEY } = require('../assets/review.js');

function county(id, x) {
  return {
    type: 'Feature',
    id,
    properties: { id },
    geometry: {
      type: 'Polygon',
      coordinates: [[[x, 28], [x + 0.1, 28], [x + 0.2, 28.05], [x + 0.2, 28.2], [x, 28.2], [x, 28]]],
    },
  };
}

function fixture(options = {}) {
  const baseline = { type: 'FeatureCollection', features: [county('other', 104), county(511503, 105)] };
  const values = new Map();
  const storage = {
    getItem: (key) => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
  };
  const now = () => '2026-12-05T00:00:00.000Z';
  const reopen = () => createReviewStore({ baseline, storage, now, ...options });
  return { baseline, store: reopen(), reopen, storage };
}

function changedGeometry(feature, delta) {
  const geometry = structuredClone(feature.geometry);
  geometry.coordinates[0][1][1] += delta;
  return geometry;
}

test('南溪区预置提案和旧版只修改局部边界', () => {
  const { baseline, store, reopen } = fixture();
  const original = baseline.features[1];
  const [proposal] = store.listProposals();
  const [old, current] = store.getFeatureHistory('511503');
  assert.equal(REVIEW_CONTEXT.localOnly, true);
  assert.equal(proposal.title, '南溪区局部边界校订');
  assert.equal(proposal.featureId, 511503);
  assert.equal(proposal.status, 'pending');
  assert.equal(proposal.isDemo, true);
  assert.equal(old.isDemo, true);
  assert.equal(old.origin, 'demo-history');
  assert.equal(current.origin, 'baseline');
  assert.deepEqual(current.feature, original);
  assert.deepEqual(store.getCurrentFeatures(), baseline);
  assert.deepEqual(store.getAcceptedFeatures(), []);
  assert.deepEqual(reopen().getFeatureHistory(511503), [old, current]);

  const [originalRing] = original.geometry.coordinates;
  for (const { geometry } of [old.feature, proposal.proposedFeature]) {
    const [ring] = geometry.coordinates;
    assert.deepEqual(ring[0], originalRing[0]);
    assert.deepEqual(ring.at(-1), ring[0]);
    const changed = ring.flatMap(([x, y], i) => x !== originalRing[i][0] || y !== originalRing[i][1] ? [i] : []);
    assert.ok(changed.length >= 1 && changed.length <= 3);
    assert.equal(changed.at(-1) - changed[0] + 1, changed.length);
  }
});

test('草案、待审修订、驳回重提、采纳和刷新后的旧新版本', () => {
  const { store, reopen } = fixture({ seedDemo: false });
  const feature = store.getFeature(511503);
  const geometry = changedGeometry(feature, 0.01);
  const revision = changedGeometry(feature, 0.02);
  const draft = store.createDraft({ featureId: '511503' });
  assert.throws(() => store.submitProposal(draft.id), /修改要素几何/);
  assert.equal(store.getProposal(draft.id).events.length, 1);
  store.updateProposal(draft.id, { geometry, title: '局部校订' });
  assert.equal(store.submitProposal(draft.id).status, 'pending');
  assert.equal(store.updateProposal(draft.id, { geometry: revision }).status, 'pending');
  assert.throws(() => store.rejectProposal(draft.id, ' '), /驳回理由/);
  const rejected = store.rejectProposal(draft.id, ' 请补充说明 ');
  assert.equal(rejected.rejectionReason, '请补充说明');
  assert.deepEqual(store.getFeature(511503), feature);
  const revised = reopen().updateProposal(draft.id, { note: '已补充演示说明' });
  assert.equal(revised.status, 'rejected');
  assert.equal(revised.rejectionReason, rejected.rejectionReason);
  assert.equal(store.submitProposal(draft.id).rejectionReason, null);
  const accepted = store.acceptProposal(draft.id);
  assert.equal(accepted.status, 'accepted');
  assert.equal(accepted.acceptedVersion, 2);
  assert.throws(() => store.updateProposal(draft.id, { note: '任意说明' }), /已采纳/);
  assert.deepEqual(accepted.events.map(({ type }) => type), [
    'created', 'updated', 'submitted', 'updated', 'rejected', 'updated', 'submitted', 'accepted',
  ]);
  assert.deepEqual(accepted.events[1].feature.geometry, geometry);
  assert.deepEqual(accepted.events[3].feature.geometry, revision);
  assert.equal(accepted.events[4].reason, '请补充说明');
  assert.deepEqual(accepted.events[4].actor, REVIEW_CONTEXT.reviewer);
  assert.equal(accepted.events.at(-1).acceptedVersion, 2);

  const restored = reopen();
  const [old, current] = restored.getFeatureHistory(511503);
  assert.deepEqual(old.feature, feature);
  assert.deepEqual(current.feature.geometry, revision);
  assert.equal(current.proposalId, draft.id);
  assert.deepEqual(restored.getFeature(511503), current.feature);
  assert.deepEqual(restored.getAcceptedFeatures(), [current.feature]);
  assert.deepEqual(restored.getProposal(draft.id), accepted);
});

test('旧基线提案须重新保存几何才能覆盖当前版本', () => {
  const { store, reopen } = fixture({ seedDemo: false });
  const second = reopen();
  const feature = store.getFeature(511503);
  const first = store.createDraft({ featureId: 511503, geometry: changedGeometry(feature, 0.01) });
  const competing = second.createDraft({ featureId: 511503, geometry: changedGeometry(feature, 0.02) });
  assert.notEqual(first.id, competing.id);
  store.submitProposal(first.id);
  second.submitProposal(competing.id);
  store.acceptProposal(first.id);
  assert.throws(() => second.acceptProposal(competing.id), /已有新版本/);
  assert.equal(second.getProposal(competing.id).status, 'pending');
  const updated = second.updateProposal(competing.id, { geometry: changedGeometry(feature, 0.03) });
  assert.equal(updated.baseVersion, 2);
  second.acceptProposal(competing.id);
  assert.equal(store.getFeatureHistory(511503).length, 3);
});

test('存储不可写时标明会话存储并保留本次操作', () => {
  const { store } = fixture({ seedDemo: false, storage: {
    getItem: () => null,
    setItem(key) {
      assert.equal(key, STORAGE_KEY);
      throw new Error('QuotaExceeded');
    },
  } });
  const draft = store.createDraft({ featureId: 511503 });
  assert.equal(store.getStorageStatus().mode, 'memory');
  assert.match(store.getStorageStatus().message, /页面关闭/);
  assert.deepEqual(store.getProposal(draft.id), draft);
});
