(function (root, factory) {
  if (typeof module === 'object' && module.exports) {
    module.exports = factory();
  } else {
    root.CTAmapReview = factory();
  }
})(globalThis, function () {
  'use strict';

  const STORAGE_KEY = 'ctamap-map-editor-preview.review.v1';
  const REVIEW_CONTEXT = Object.freeze({
    localOnly: true,
    source: 'T2026',
    persistenceNotice: '提案和审核记录仅保存在此浏览器的 localStorage 中。',
    previewNotice: 'T2026 简化县界仅供预览。',
    historyNotice: '旧版几何为演示生成，仅用于比较本地编辑变化。',
    identityNotice: '所有身份、提交和审核均为本地模拟。',
    author: Object.freeze({ id: 'demo-editor', name: '演示编辑员', simulated: true }),
    reviewer: Object.freeze({ id: 'demo-reviewer', name: '演示审核员', simulated: true }),
  });

  const GEOMETRY_DEPTH = Object.freeze({
    Point: 0,
    MultiPoint: 1,
    LineString: 1,
    MultiLineString: 2,
    Polygon: 2,
    MultiPolygon: 3,
  });

  function copy(value) {
    return JSON.parse(JSON.stringify(value));
  }

  function validId(id) {
    return typeof id === 'number' && Number.isFinite(id) ||
      typeof id === 'string' && id.trim().length > 0;
  }

  function featureIndex(baseline) {
    if (baseline?.type !== 'FeatureCollection' || !Array.isArray(baseline.features)) {
      throw new Error('基线必须是 GeoJSON FeatureCollection。');
    }
    const features = new Map();
    const declaredIds = new Set();
    const ids = baseline.features.map((feature) => {
      if (feature?.type !== 'Feature' || (feature.geometry !== null && !validGeometry(feature.geometry))) {
        throw new Error('基线含无效的 GeoJSON Feature。');
      }
      const id = validId(feature.id) ? feature.id : feature.properties?.id;
      if (validId(id)) {
        if (declaredIds.has(String(id))) throw new Error(`要素 ID 重复：${id}`);
        declaredIds.add(String(id));
      }
      return id;
    });
    baseline.features.forEach((feature, index) => {
      let id = ids[index];
      if (!validId(id)) {
        id = `preview-feature-${index + 1}`;
        while (declaredIds.has(id)) id = `_${id}`;
      }
      features.set(String(id), copy({ ...feature, id }));
    });
    return features;
  }

  function validCoordinates(coordinates, depth) {
    if (!Array.isArray(coordinates)) return false;
    if (depth === 0) {
      if (coordinates.length < 2) return false;
      for (const value of coordinates) {
        if (!Number.isFinite(value)) return false;
      }
    } else {
      for (const part of coordinates) {
        if (!validCoordinates(part, depth - 1)) return false;
      }
    }
    return true;
  }

  function validLine(line) {
    return line.length >= 2;
  }

  function validRing(ring) {
    const first = ring[0];
    const last = ring[ring.length - 1];
    return ring.length >= 4 && first.length === last.length && first.every((value, i) => value === last[i]);
  }

  function validGeometry(geometry) {
    if (!geometry || typeof geometry !== 'object') return false;
    const { type, coordinates } = geometry;
    if (type === 'GeometryCollection') {
      return Array.isArray(geometry.geometries) && [...geometry.geometries].every(validGeometry);
    }
    if (typeof type !== 'string' || !Object.hasOwn(GEOMETRY_DEPTH, type) ||
        !validCoordinates(coordinates, GEOMETRY_DEPTH[type])) {
      return false;
    }
    switch (type) {
      case 'LineString': return validLine(coordinates);
      case 'MultiLineString': return coordinates.every(validLine);
      case 'Polygon': return coordinates.every(validRing);
      case 'MultiPolygon': return coordinates.every((polygon) => polygon.every(validRing));
      default: return true;
    }
  }

  function withGeometry(feature, geometry) {
    if (geometry !== null && !validGeometry(geometry)) throw new Error('请输入有效的 GeoJSON 几何。');
    const updated = copy({ ...feature, geometry });
    delete updated.bbox;
    return updated;
  }

  function geometryData(geometry) {
    if (geometry === null) return null;
    if (geometry.type === 'GeometryCollection') {
      return [geometry.type, geometry.geometries.map(geometryData)];
    }
    return [geometry.type, geometry.coordinates];
  }

  function hasGeometryChange(proposal) {
    return JSON.stringify(geometryData(proposal.baseFeature.geometry)) !==
      JSON.stringify(geometryData(proposal.proposedFeature.geometry));
  }

  function demoGeometry(geometry, direction) {
    const coordinates = copy(geometry.coordinates);
    const polygons = geometry.type === 'Polygon' ? [coordinates] : coordinates;
    const ring = polygons.reduce((longest, [outer]) => outer?.length > longest.length ? outer : longest, []);
    if (ring.length < 4) return null;

    // Keep the first and closing positions fixed and taper the offset toward them.
    const count = Math.min(3, ring.length - 3);
    const start = Math.floor((ring.length - count) / 2);
    const left = ring[start - 1];
    const right = ring[start + count];
    const dx = right[0] - left[0];
    const dy = right[1] - left[1];
    const chord = Math.hypot(dx, dy);
    if (chord === 0) return null;

    let [minX, minY] = ring[0];
    let [maxX, maxY] = ring[0];
    for (const [x, y] of ring) {
      minX = Math.min(minX, x);
      minY = Math.min(minY, y);
      maxX = Math.max(maxX, x);
      maxY = Math.max(maxY, y);
    }
    const offset = direction * Math.min(Math.min(maxX - minX, maxY - minY) * 0.015, chord * 0.08);
    if (offset === 0) return null;

    for (let i = 0; i < count; i += 1) {
      const position = ring[start + i];
      const weight = Math.sin(Math.PI * (i + 1) / (count + 1));
      position[0] -= dy / chord * offset * weight;
      position[1] += dx / chord * offset * weight;
    }
    return { type: geometry.type, coordinates };
  }

  function record(proposal, type, at, actor, reason = null) {
    const event = { type, at, actor, reason, revision: proposal.revision, status: proposal.status, baseVersion: proposal.baseVersion };
    if (type === 'accepted') event.acceptedVersion = proposal.acceptedVersion;
    event.feature = proposal.proposedFeature;
    event.title = proposal.title;
    event.note = proposal.note;
    proposal.updatedAt = at;
    proposal.events.push(event);
  }

  function newProposal(id, current, input, at, isPreset = false) {
    const proposal = {
      id,
      featureId: current.feature.id,
      status: 'draft',
      title: input.title?.trim() || '县界几何修改',
      note: input.note?.trim() || '',
      baseVersion: current.version,
      baseFeature: current.feature,
      proposedFeature: input.geometry === undefined ? current.feature : withGeometry(current.feature, input.geometry),
      revision: 1,
      rejectionReason: null,
      createdAt: at,
      updatedAt: at,
      isPreset,
      isDemo: true,
      events: [],
    };
    record(proposal, 'created', at, REVIEW_CONTEXT.author);
    return proposal;
  }

  function versionEntry(version, feature, origin, note, createdAt = null, proposalId = null, actor = null) {
    return { version, feature, origin, note, createdAt, proposalId, actor, isDemo: origin !== 'baseline' };
  }

  function seedState(features, seedDemo, now) {
    const state = { nextId: 1, proposals: [], histories: {} };
    if (!seedDemo) return state;
    const preferred = features.get('511503');
    const remaining = [...features.values()].filter((feature) => feature !== preferred);
    const candidates = preferred ? [preferred, ...remaining] : remaining;
    for (const feature of candidates) {
      const geometry = feature.geometry;
      if (!geometry || !['Polygon', 'MultiPolygon'].includes(geometry.type)) continue;
      const oldGeometry = demoGeometry(geometry, -0.8);
      const proposedGeometry = demoGeometry(geometry, 1);
      if (!oldGeometry || !proposedGeometry) continue;

      const at = now();
      const oldFeature = withGeometry(feature, oldGeometry);
      const old = versionEntry(1, oldFeature, 'demo-history', REVIEW_CONTEXT.historyNotice, at, null, REVIEW_CONTEXT.author);
      const current = versionEntry(2, feature, 'baseline', REVIEW_CONTEXT.previewNotice, at);
      const input = {
        title: feature === preferred ? '南溪区局部边界校订' : '局部边界校订',
        note: '预置演示提案。局部偏移用于比较几何和模拟审核。',
        geometry: proposedGeometry,
      };
      const proposal = newProposal('demo-proposal', current, input, at, true);
      proposal.status = 'pending';
      proposal.revision += 1;
      record(proposal, 'submitted', at, REVIEW_CONTEXT.author);
      state.histories[`id:${feature.id}`] = [old, current];
      state.proposals.push(proposal);
      break;
    }
    return state;
  }

  function createReviewStore({ baseline, storage, storageKey = STORAGE_KEY, seedDemo = true, now = () => new Date().toISOString() }) {
    const features = featureIndex(baseline);
    let state;
    let storedText;
    let storageIssue = null;

    function refreshState() {
      if (storageIssue !== null) return;
      try {
        storage ??= globalThis.localStorage;
        if (!storage) throw new Error('localStorage unavailable');
        const saved = storage.getItem(storageKey);
        if (saved === storedText) return;
        if (saved === null) {
          state = seedState(features, seedDemo, now);
        } else {
          const parsed = JSON.parse(saved);
          if (!Number.isSafeInteger(parsed?.nextId) || parsed.nextId < 1 || !Array.isArray(parsed.proposals) ||
              !parsed.histories || typeof parsed.histories !== 'object' || Array.isArray(parsed.histories)) {
            throw new Error('Invalid saved review state');
          }
          state = parsed;
        }
        storedText = saved;
      } catch {
        storageIssue = '无法读取本地存储，当前演示记录仅保留至页面关闭。';
      }
    }

    function persist(next) {
      if (storageIssue === null) {
        try {
          const serialized = JSON.stringify(next);
          storage.setItem(storageKey, serialized);
          storedText = serialized;
        } catch {
          storageIssue = '无法写入本地存储，本次改动仅保留至页面关闭。';
        }
      }
      state = next;
    }

    refreshState();
    if (!state || storedText === null) persist(state ?? seedState(features, seedDemo, now));

    function history(id, fromState = state) {
      const original = features.get(String(id));
      if (!original) return [];
      return fromState.histories[`id:${id}`] || [versionEntry(1, original, 'baseline', REVIEW_CONTEXT.previewNotice)];
    }

    function currentVersion(id, fromState = state) {
      return history(id, fromState).at(-1);
    }

    function getProposal(id) {
      return state.proposals.find((proposal) => proposal.id === id);
    }

    function changeProposal(id, change, revision) {
      refreshState();
      const index = state.proposals.findIndex((proposal) => proposal.id === id);
      if (index === -1) throw new Error('找不到该提案。');
      const proposal = copy(state.proposals[index]);
      if (revision !== undefined && revision !== proposal.revision) {
        throw Object.assign(new Error('其他页面已修改此提案。请读取最新修订。'), { code: 'stale_revision' });
      }
      const next = { ...state, proposals: state.proposals.slice() };
      change(proposal, next, now());
      next.proposals[index] = proposal;
      persist(next);
      return copy(proposal);
    }

    function requireStatus(proposal, statuses, message) {
      if (!statuses.includes(proposal.status)) throw new Error(message);
    }

    function requireCurrentBase(proposal, current) {
      if (!current || proposal.baseVersion !== current.version) {
        throw Object.assign(new Error('当前要素已有新版本，请基于当前几何重新保存提案。'), { code: 'stale_base' });
      }
    }

    function requireGeometryChange(proposal) {
      if (!hasGeometryChange(proposal)) throw new Error('请先修改要素几何。');
    }

    return Object.freeze({
      getStorageStatus() {
        return { mode: storageIssue === null ? 'localStorage' : 'memory', message: storageIssue || REVIEW_CONTEXT.persistenceNotice };
      },
      getAcceptedFeatures() {
        refreshState();
        const accepted = [];
        for (const versions of Object.values(state.histories)) {
          const current = versions.at(-1);
          if (current?.origin === 'accepted-proposal' && features.has(String(current.feature.id))) {
            accepted.push(copy(current.feature));
          }
        }
        return accepted;
      },
      getCurrentFeatures() {
        refreshState();
        const current = [...features.values()].map((feature) => currentVersion(feature.id).feature);
        return copy({ type: 'FeatureCollection', features: current });
      },
      getFeature(id) {
        refreshState();
        return copy(currentVersion(id)?.feature ?? null);
      },
      getFeatureHistory(id) {
        refreshState();
        return copy(history(id));
      },
      listProposals() {
        refreshState();
        return copy(state.proposals.slice().reverse());
      },
      getProposal(id) {
        refreshState();
        return copy(getProposal(id) ?? null);
      },
      createDraft(input) {
        refreshState();
        const current = currentVersion(input.featureId);
        if (!current) throw new Error('找不到基线要素。');
        if (input.baseVersion !== undefined) requireCurrentBase(input, current);
        const proposal = newProposal(`proposal-${state.nextId}`, current, input, now());
        persist({ ...state, nextId: state.nextId + 1, proposals: [...state.proposals, proposal] });
        return copy(proposal);
      },
      updateProposal(id, patch, revision) {
        return changeProposal(id, (proposal, next, at) => {
          requireStatus(proposal, ['draft', 'pending', 'rejected'], '已采纳或作者已关闭的提案不能再修改。');
          const current = currentVersion(proposal.featureId, next);
          const baseVersion = patch.baseVersion ?? patch.expectedCurrentVersion;
          if (baseVersion !== undefined) requireCurrentBase({ baseVersion }, current);
          if (patch.geometry !== undefined) {
            if (!current) throw new Error('找不到基线要素。');
            proposal.baseVersion = current.version;
            proposal.baseFeature = current.feature;
            proposal.proposedFeature = withGeometry(current.feature, patch.geometry);
          }
          if (patch.title !== undefined) proposal.title = patch.title.trim() || '县界几何修改';
          if (patch.note !== undefined) proposal.note = patch.note.trim();
          if (proposal.status === 'pending') requireGeometryChange(proposal);
          proposal.revision += 1;
          record(proposal, 'updated', at, REVIEW_CONTEXT.author);
        }, revision);
      },
      disposeProposal(id, action, revision) {
        return changeProposal(id, (proposal, _next, at) => {
          const status = action === 'void' ? 'draft' : action === 'withdraw' ? 'pending' : null;
          requireStatus(proposal, [status], '当前提案状态不允许此操作。');
          proposal.status = action === 'void' ? 'voided' : 'withdrawn';
          proposal.revision += 1;
          record(proposal, proposal.status, at, REVIEW_CONTEXT.author);
        }, revision);
      },
      submitProposal(id, revision) {
        return changeProposal(id, (proposal, next, at) => {
          requireStatus(proposal, ['draft', 'rejected'], '只有草案或已驳回提案可以提交。');
          requireCurrentBase(proposal, currentVersion(proposal.featureId, next));
          requireGeometryChange(proposal);
          proposal.status = 'pending';
          proposal.rejectionReason = null;
          proposal.revision += 1;
          record(proposal, 'submitted', at, REVIEW_CONTEXT.author);
        }, revision);
      },
      rejectProposal(id, reason, revision) {
        return changeProposal(id, (proposal, next, at) => {
          requireStatus(proposal, ['pending'], '只有待审提案可以驳回。');
          if (typeof reason !== 'string' || !reason.trim()) throw new Error('请填写驳回理由。');
          proposal.status = 'rejected';
          proposal.rejectionReason = reason.trim();
          proposal.revision += 1;
          record(proposal, 'rejected', at, REVIEW_CONTEXT.reviewer, proposal.rejectionReason);
        }, revision);
      },
      acceptProposal(id, revision) {
        return changeProposal(id, (proposal, next, at) => {
          requireStatus(proposal, ['pending'], '只有待审提案可以采纳。');
          const versions = history(proposal.featureId, next);
          const current = versions.at(-1);
          requireCurrentBase(proposal, current);
          requireGeometryChange(proposal);
          proposal.status = 'accepted';
          proposal.acceptedVersion = current.version + 1;
          proposal.revision += 1;
          record(proposal, 'accepted', at, REVIEW_CONTEXT.reviewer);
          const accepted = versionEntry(proposal.acceptedVersion, proposal.proposedFeature, 'accepted-proposal',
            proposal.note, at, proposal.id, REVIEW_CONTEXT.reviewer);
          next.histories = { ...next.histories, [`id:${proposal.featureId}`]: [...versions, accepted] };
        }, revision);
      },
    });
  }

  return Object.freeze({ createReviewStore, REVIEW_CONTEXT, STORAGE_KEY });
});
