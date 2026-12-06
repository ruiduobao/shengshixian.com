const byId = (id) => document.getElementById(id);

function showMessage(id, message = '') {
  const node = byId(id);
  node.textContent = message;
  node.hidden = !message;
}

function displayValue(value) {
  if (value === null) return '空值（null）';
  if (value === '') return '空字符串';
  return String(value);
}

function featureLabel(feature) {
  const name = Object.entries(feature.values).find(([field, value]) =>
    value && ['name_zh', '中文名', '名称', '地名', '县名', '区县名称', 'name'].includes(field.toLowerCase())
  )?.[1];
  return [feature.year, name, feature.feature_id].filter(Boolean).join(' · ');
}

function fillSelect(select, caption, entries, selected = '') {
  select.replaceChildren(new Option(caption, ''), ...entries.map(([value, label]) => new Option(label, value)));
  select.value = selected;
}

function changeRow(feature, field, oldValue, value) {
  const row = document.createElement('li');
  const heading = document.createElement('strong');
  const details = document.createElement('dl');
  heading.textContent = `${featureLabel(feature)} · ${field}`;
  for (const [label, content] of [['原值', oldValue], ['新值', value]]) {
    const term = document.createElement('dt');
    const description = document.createElement('dd');
    term.textContent = label;
    description.textContent = displayValue(content);
    details.append(term, description);
  }
  row.append(heading, details);
  return row;
}

function init({ readSnapshot, parseSnapshot, collectDraftChanges, makeProposal, createIssueIntake, downloadProposal,
  ZIGONG_EXAMPLE, ISSUES_URL }) {
  const fileInput = byId('snapshot-file');
  const example = byId('example');
  const form = byId('proposal-form');
  const formFields = byId('edit-fields');
  const targetSelect = byId('feature');
  const fieldSelect = byId('field');
  const newValue = byId('new-value');
  const reason = byId('reason');
  const title = byId('evidence-title');
  const url = byId('evidence-url');
  const locator = byId('evidence-locator');
  const previewEmpty = byId('preview-empty');
  const reviewStatus = byId('review-status');
  const sourceStatus = byId('source-status');
  const issues = byId('issues');
  const newIssue = byId('new-issue');
  const issueBody = byId('issue-body');
  const stageButton = byId('stage-change');
  const draftList = byId('draft-changes');
  const draftStatus = byId('draft-status');
  const previewList = byId('preview-changes');

  let draft = new Map();
  let snapshot;
  let sourceLabel;
  let proposal;
  let sourceRequest = 0;
  let targets = new Map();

  const editorParams = new URLSearchParams(location.hash.slice(1));
  const editorFeature = editorParams.get('feature');
  const editorYearText = editorParams.get('year') || '';
  const editorYear = Number(editorYearText);
  const editorTarget = editorFeature && editorFeature.length <= 250 && !/[\p{C}\p{Z}]/u.test(editorFeature)
    && /^\d{4}$/.test(editorYearText) && editorYear >= 1949 && editorYear <= 2026;
  const editorLabel = editorTarget ? `地图所选 T${editorYear} · ${editorFeature}` : '';
  if (editorTarget) showMessage('editor-target', `${editorLabel}。请导入包含该要素的正式快照。`);

  issues.href = ISSUES_URL;
  issues.hidden = false;
  fileInput.disabled = false;
  example.disabled = false;

  function updateSourceStatus(loading = false) {
    sourceStatus.toggleAttribute('data-ready', Boolean(snapshot) && !loading);
    sourceStatus.textContent = loading ? '正在读取快照…' : snapshot
      ? `${sourceLabel} · 基线版本 ${snapshot.base_revision} · ${targets.size} 条记录`
      : '尚未载入快照';
  }

  function resetPreview(message) {
    if (proposal) {
      byId('preview').hidden = true;
      byId('issue-actions').hidden = true;
      newIssue.removeAttribute('href');
      issueBody.value = '';
      byId('issue-title').value = '';
      byId('proposal-json').textContent = '';
      previewList.replaceChildren();
      byId('issue-copy').open = false;
      byId('copy-status').textContent = '';
      previewEmpty.hidden = false;
    }
    proposal = undefined;
    reviewStatus.textContent = '工作台尚未生成提案。';
    byId('preview-status').textContent = message || '';
    showMessage('preview-error');
  }

  function clearFormError() {
    const invalid = form.querySelector('[aria-invalid]');
    if (invalid) {
      invalid.removeAttribute('aria-invalid');
      invalid.removeAttribute('aria-describedby');
    }
    showMessage('form-error');
    showMessage('draft-error');
  }

  function updateOldValue() {
    const selected = fieldSelect.value;
    byId('current').hidden = !selected;
    if (selected) byId('old-value').textContent = displayValue(targets.get(targetSelect.value).values[selected]);
    newValue.value = '';
  }

  function updateFields(selected = '') {
    const target = targets.get(targetSelect.value);
    const fields = target ? Object.keys(target.values) : [];
    const caption = target ? (fields.length ? '请选择属性字段' : '此记录无可编辑属性') : '请先选择目标';
    fillSelect(fieldSelect, caption, fields.map((field) => [field, field]), selected || (fields.length === 1 ? fields[0] : ''));
    fieldSelect.disabled = !fields.length;
    updateOldValue();
  }

  function setSnapshot(value, label, sample) {
    snapshot = value;
    sourceLabel = label;
    targets = new Map(snapshot.features.map((feature) => [feature.feature_id, feature]));
    draft.clear();
    renderDraft();
    form.reset();
    clearFormError();
    resetPreview();
    const first = snapshot.features[0];
    const targetOptions = [...targets].map(([id, feature]) => [id, featureLabel(feature)]);
    const fromEditor = !sample && editorTarget;
    const matchingTarget = fromEditor && targets.get(editorFeature)?.year === editorYear;
    fillSelect(targetSelect, '请选择目标记录', targetOptions,
      fromEditor ? (matchingTarget ? editorFeature : '') : targets.size === 1 ? first.feature_id : '');
    if (editorTarget) showMessage('editor-target', sample ? '' : matchingTarget
      ? `${editorLabel}。已从快照选中。` : `${editorLabel}。这份快照中没有该记录。`);
    if (sample) {
      const [sampleField, sampleValue] = Object.entries(sample.changes[first.feature_id].properties)[0];
      updateFields(sampleField);
      newValue.value = sampleValue;
      reason.value = sample.reason;
      const [sampleEvidence] = sample.evidence;
      title.value = sampleEvidence.title;
      url.value = sampleEvidence.url;
      locator.value = sampleEvidence.locator;
    } else {
      updateFields();
    }
    formFields.disabled = false;
    updateSourceStatus();
  }

  fileInput.addEventListener('change', async () => {
    const file = fileInput.files[0];
    fileInput.value = '';
    if (!file) return;
    const request = ++sourceRequest;
    showMessage('source-error');
    formFields.disabled = true;
    updateSourceStatus(true);
    try {
      const loaded = await readSnapshot(file);
      if (request === sourceRequest) setSnapshot(loaded, file.name);
    } catch (error) {
      if (request !== sourceRequest) return;
      formFields.disabled = !snapshot;
      updateSourceStatus();
      const kept = snapshot ? ' 当前快照仍可继续使用。' : '';
      showMessage('source-error', `无法导入快照。请检查是否为有效的 CTAmap 导出 JSON。${error.message}${kept}`);
    }
  });

  example.addEventListener('click', () => {
    ++sourceRequest;
    showMessage('source-error');
    try {
      const sample = structuredClone(ZIGONG_EXAMPLE);
      setSnapshot(parseSnapshot(sample.snapshot), '自贡 T2006 文号案例', sample);
    } catch (error) {
      formFields.disabled = !snapshot;
      updateSourceStatus();
      showMessage('source-error', `无法载入自贡案例。${error.message}`);
    }
  });

  targetSelect.addEventListener('change', () => updateFields());
  fieldSelect.addEventListener('change', updateOldValue);
  form.addEventListener('input', () => {
    clearFormError();
    if (proposal) resetPreview('表单已修改，请重新生成提案。');
  });

  function formError(message, control, region = 'form-error') {
    showMessage(region, message);
    if (control && !control.disabled) {
      control.setAttribute('aria-invalid', 'true');
      control.setAttribute('aria-describedby', region);
      control.focus();
    }
  }

  function renderDraft(message = '') {
    const rows = [...draft].map(([key, entry], index) => {
      const { featureId, field, value } = entry;
      const feature = targets.get(featureId);
      const row = changeRow(feature, field, feature.values[field], value);
      const remove = document.createElement('button');
      remove.type = 'button';
      remove.className = 'button secondary';
      remove.textContent = '移除';
      remove.setAttribute('aria-label', `移除 ${featureLabel(feature)} · ${field}`);
      remove.addEventListener('click', () => {
        draft.delete(key);
        renderDraft('已移除该项。');
        clearFormError();
        resetPreview('草稿已修改，请重新生成提案。');
        const remaining = draftList.querySelectorAll('button');
        (remaining[index] || remaining[index - 1] || stageButton).focus();
      });
      row.append(remove);
      return row;
    });
    draftList.replaceChildren(...rows);
    draftList.hidden = !rows.length;
    draftStatus.textContent = (message || rows.length) ? `${message}草稿中有 ${rows.length} 项改动。` : '';
  }

  function draftWithCurrentChange(region) {
    const featureId = targetSelect.value;
    const field = fieldSelect.value;
    const value = newValue.value.trim();
    const required = [
      [targets.get(featureId), targetSelect, '请选择目标记录。'],
      [field, fieldSelect, fieldSelect.disabled ? '请选择一条有可编辑属性的目标记录。' : '请选择属性字段。'],
      [value, newValue, '请输入新值。'],
    ];
    const missing = required.find(([provided]) => !provided);
    if (missing) {
      formError(missing[2], missing[1].disabled ? targetSelect : missing[1], region);
      return;
    }
    const key = JSON.stringify([featureId, field]);
    const next = new Map(draft);
    next.set(key, { featureId, field, value });
    try {
      return { next, key, changes: collectDraftChanges(snapshot, next.values()) };
    } catch (error) {
      formError(error.message, newValue, region);
    }
  }

  stageButton.addEventListener('click', () => {
    clearFormError();
    const staged = draftWithCurrentChange('draft-error');
    if (!staged) return;
    const replaced = draft.has(staged.key);
    draft = staged.next;
    newValue.value = '';
    resetPreview('草稿已修改，请重新生成提案。');
    renderDraft(replaced ? '已更新该项。' : '已加入该项。');
  });

  form.addEventListener('submit', (event) => {
    event.preventDefault();
    if (formFields.disabled) return;
    clearFormError();
    const includeCurrent = !draft.size || newValue.value.trim() !== '';
    const staged = includeCurrent ? draftWithCurrentChange() : null;
    if (includeCurrent && !staged) return;
    const evidence = { title: title.value.trim(), url: url.value.trim(), locator: locator.value.trim() };
    const required = [
      [reason.value.trim(), reason, '请填写修改理由。'],
      [evidence.title, title, '请填写证据标题。'],
      [evidence.url, url, '请填写公开证据 URL。'],
      [evidence.locator, locator, '请填写证据在来源中的具体位置。'],
    ];
    const missing = required.find(([provided]) => !provided);
    if (missing) return formError(missing[2], missing[1].disabled ? targetSelect : missing[1]);
    if (!/^https?:\/\//i.test(evidence.url) || !url.validity.valid) {
      return formError('请输入以 http:// 或 https:// 开头的公开证据 URL。', url);
    }

    try {
      const changes = staged?.changes ?? collectDraftChanges(snapshot, draft.values());
      const candidate = makeProposal(snapshot, changes, reason.value.trim(), [evidence]);
      const intake = createIssueIntake(candidate);
      if (staged) {
        draft = staged.next;
        newValue.value = '';
        renderDraft();
      }
      proposal = candidate;
      previewList.replaceChildren(...candidate.targets.flatMap(target => {
        const feature = targets.get(target.feature_id);
        return Object.entries(target.new_values).map(([field, value]) =>
          changeRow(feature, field, target.old_values[field], value));
      }));
      byId('proposal-json').textContent = intake.json;
      previewEmpty.hidden = true;
      byId('preview').hidden = false;
      showMessage('preview-error');
      byId('preview-status').textContent = '提案已生成，可下载 JSON。';
      byId('preview-heading').focus();
      byId('issue-title').value = intake.title;
      issueBody.value = intake.body;
      newIssue.href = intake.url;
      byId('issue-help').textContent = intake.instructions;
      byId('issue-actions').hidden = false;
      reviewStatus.textContent = '本地提案已生成，等待你提交。提交后可在 Issue 中查看审核进度。';
    } catch (error) {
      formError(`无法生成提案。${error.message}`);
    }
  });

  byId('download').addEventListener('click', async () => {
    if (!proposal) return;
    const current = proposal;
    showMessage('preview-error');
    try {
      await downloadProposal(current);
      if (proposal === current) byId('preview-status').textContent = '已请求下载提案 JSON。';
    } catch (error) {
      if (proposal === current) showMessage('preview-error', `下载失败。${error.message}`);
    }
  });

  byId('copy').addEventListener('click', async () => {
    if (!proposal) return;
    const current = proposal;
    try {
      await navigator.clipboard.writeText(issueBody.value);
      if (proposal === current) byId('copy-status').textContent = '已复制 Issue 正文。';
    } catch {
      if (proposal !== current) return;
      issueBody.focus();
      issueBody.select();
      byId('copy-status').textContent = '请使用键盘或浏览器菜单复制已选中的正文。';
    }
  });
}

import('./proposals.mjs').then(init).catch(() => {
  showMessage('startup-error', '工作台暂时无法载入。请刷新页面后重试。');
});
