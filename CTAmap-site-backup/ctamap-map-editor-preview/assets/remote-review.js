export class ApiError extends Error {
  constructor(message, status, code, details) {
    super(message);
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

export function createApi(baseURL) {
  const root = new URL(baseURL, location.href);
  if (root.origin !== location.origin) throw new Error('提案 API 必须与预览页面同源。');
  if (!root.pathname.endsWith('/')) root.pathname += '/';
  const editTokens = new Map();
  const tokenPrefix = `ctamap:edit:${root.pathname}:`;
  const key = (id) => `${tokenPrefix}${id}`;

  function editToken(id) {
    try {
      return editTokens.get(id) || localStorage.getItem(key(id));
    } catch {
      return editTokens.get(id);
    }
  }

  function rememberToken(id, token) {
    if (!id || !token) return;
    editTokens.set(id, token);
    try { localStorage.setItem(key(id), token); } catch { /* The in-memory token remains available. */ }
  }

  async function request(path, { method = 'GET', query, body, token, signal } = {}) {
    const url = new URL(path, root);
    for (const [name, value] of Object.entries(query || {})) {
      if (value !== undefined && value !== null) url.searchParams.set(name, value);
    }
    let response;
    let result;
    try {
      const timeout = AbortSignal.timeout(12000);
      response = await fetch(url, {
        method, credentials: 'same-origin', headers: {
          Accept: 'application/json',
          ...(body !== undefined ? { 'Content-Type': 'application/json' } : {}),
          ...(token ? { Authorization: `Bearer ${token}` } : {}),
        },
        body: body === undefined ? undefined : JSON.stringify(body),
        signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
        cache: 'no-store',
      });
      if (response.headers.get('content-type')?.includes('json')) result = await response.json();
    } catch {
      if (signal?.aborted) throw signal.reason;
      throw new ApiError('提案服务暂时无法连接，请重试。', 0);
    }
    if (response.ok && result) return result;
    if (response.status === 401 || response.status === 403) {
      throw new ApiError('当前账号或编辑凭证无权执行此操作。', response.status, result?.error?.code);
    }
    const error = result?.error;
    if (response.status === 409) {
      const topologyConflict = ['shared_boundary_overlap', 'shared_boundary_gap', 'unverified_outer_boundary',
        'boundary_neighborhood_changed', 'boundary_validation_unavailable'].includes(error?.code);
      const message = (topologyConflict && error.message) || {
        changes_revision_conflict: '本省已采纳边界或基线有更新，请重新加载全部变更。',
        baseline_unavailable: '在线库缺少可验证的本省基线分片。',
        stale_revision: '其他页面已修改此提案。请读取最新修订。',
        stale_base: '已采纳边界出现新版本。请核对并更新基准。',
        invalid_transition: '当前提案状态不允许此操作。',
        unchanged_geometry: '提案边界与基准一致。请调整后再提交审核。',
      }[error?.code] || '提案或要素已有新版本。请刷新后核对变更。';
      throw new ApiError(message, 409, error?.code, error?.details);
    }
    const message = error?.message || result?.message || `提案服务请求失败（HTTP ${response.status}）。`;
    throw new ApiError(message, response.status, error?.code, error?.details);
  }

  const proposalPath = (id) => `proposals/${encodeURIComponent(id)}`;
  const featurePath = (year, id) => `years/${year}/features/${encodeURIComponent(id)}`;
  return {
    config: ({ signal } = {}) => request('config', { signal }),
    feature: (year, id) => request(featurePath(year, id)),
    versions: (year, id, cursor) => request(`${featurePath(year, id)}/versions`, { query: { cursor } }),
    version: (year, id, version) => request(`${featurePath(year, id)}/versions/${encodeURIComponent(version)}`),
    accepted: (year, provinceCode, cursor) => request(`years/${year}/features`, { query: { provinceCode, cursor } }),
    changes: (year, provinceCode, cursor, { signal, limit } = {}) =>
      request(`years/${year}/changes`, { query: { provinceCode, cursor, limit }, signal }),
    list: (query, { signal } = {}) => request('proposals', { query, signal }),
    proposal: (id, { publicOnly = false } = {}) => request(proposalPath(id), { token: publicOnly ? null : editToken(id) }),
    ownedSummary: (id) => request(`${proposalPath(id)}/summary`, { token: editToken(id) }),
    events: (id, cursor, { publicOnly = false, summary = false } = {}) =>
      request(`${proposalPath(id)}/events`, { query: { cursor, view: summary ? 'summary' : null }, token: publicOnly ? null : editToken(id) }),
    event: (id, revision, { publicOnly = false } = {}) =>
      request(`${proposalPath(id)}/events`, { query: { revision }, token: publicOnly ? null : editToken(id) }),
    async create(body) {
      const result = await request('proposals', { method: 'POST', body });
      rememberToken(result.proposal?.id, result.editToken);
      return result;
    },
    update: (id, body) => request(proposalPath(id), { method: 'PATCH', body, token: editToken(id) }),
    submit: (id, body) => request(`${proposalPath(id)}/submit`, { method: 'POST', body, token: editToken(id) }),
    dispose: (id, action, revision) => request(`${proposalPath(id)}/${action}`, {
      method: 'POST', body: { revision }, token: editToken(id),
    }),
    decision: (id, action, body, token) => request(`${proposalPath(id)}/${action}`, { method: 'POST', body, token }),
    canEdit: (id) => Boolean(editToken(id)),
    ownedIds() {
      const ids = new Set(editTokens.keys());
      try {
        for (let i = 0; i < localStorage.length; i += 1) {
          const item = localStorage.key(i);
          if (item.startsWith(tokenPrefix)) ids.add(item.slice(tokenPrefix.length));
        }
      } catch { /* Browser storage may be unavailable. */ }
      return [...ids];
    },
  };
}

let turnstileScript;
function loadTurnstile() {
  if (window.turnstile) return Promise.resolve(window.turnstile);
  turnstileScript ??= new Promise((resolve, reject) => {
    const script = document.createElement('script');
    const timer = setTimeout(failed, 12000);
    function failed() {
      clearTimeout(timer);
      script.remove();
      reject(new Error('在线验证暂时无法加载，请重试。'));
    }
    script.src = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit';
    script.async = true;
    script.onload = () => {
      clearTimeout(timer);
      if (window.turnstile) window.turnstile.ready(() => resolve(window.turnstile));
      else failed();
    };
    script.onerror = failed;
    document.head.append(script);
  }).catch((error) => {
    turnstileScript = null;
    throw error;
  });
  return turnstileScript;
}

export async function requestVerification(config) {
  if (config.postingMode === 'local') return undefined;
  if (config.postingMode !== 'turnstile' || !config.turnstileSiteKey) {
    throw new Error('当前在线工作区未开放新建提案。');
  }
  const widget = await loadTurnstile();
  const dialog = document.getElementById('verification-dialog');
  const container = document.getElementById('verification-widget');
  const feedback = document.getElementById('verification-feedback');
  feedback.textContent = '请完成验证。';
  dialog.showModal();
  return new Promise((resolve, reject) => {
    let verified;
    let widgetId;
    dialog.addEventListener('close', () => {
      if (widgetId !== undefined) widget.remove(widgetId);
      container.replaceChildren();
      if (verified) resolve(verified);
      else reject(new Error('在线验证已取消。'));
    }, { once: true });
    try {
      widgetId = widget.render(container, {
        sitekey: config.turnstileSiteKey,
        action: config.turnstileAction,
        callback(token) { verified = token; dialog.close(); },
        'error-callback'() { feedback.textContent = '在线验证失败，请取消后重试。'; },
        'expired-callback'() { feedback.textContent = '验证已过期，请重新完成验证。'; },
      });
    } catch {
      feedback.textContent = '在线验证暂时无法加载，请取消后重试。';
    }
  });
}
