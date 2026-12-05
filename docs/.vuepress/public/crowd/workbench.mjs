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

function init({ readSnapshot, parseSnapshot, makeProposal, createIssueIntake, downloadProposal, ZIGONG_EXAMPLE, ISSUES_URL }) {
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

  let snapshot;
  let sourceLabel;
  let proposal;
  let sourceRequest = 0;
  let targets = new Map();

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
    form.reset();
    clearFormError();
    resetPreview();
    const first = snapshot.features[0];
    const targetOptions = [...targets].map(([id, feature]) => [id, featureLabel(feature)]);
    fillSelect(targetSelect, '请选择目标记录', targetOptions, targets.size === 1 ? first.feature_id : '');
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

  function formError(message, control) {
    showMessage('form-error', message);
    if (control && !control.disabled) {
      control.setAttribute('aria-invalid', 'true');
      control.setAttribute('aria-describedby', 'form-error');
      control.focus();
    }
  }

  form.addEventListener('submit', (event) => {
    event.preventDefault();
    if (formFields.disabled) return;
    clearFormError();
    const selection = targets.get(targetSelect.value);
    const field = fieldSelect.value;
    const value = newValue.value.trim();
    const evidence = { title: title.value.trim(), url: url.value.trim(), locator: locator.value.trim() };
    const required = [
      [selection, targetSelect, '请选择目标记录。'],
      [field, fieldSelect, fieldSelect.disabled ? '请选择一条有可编辑属性的目标记录。' : '请选择属性字段。'],
      [value, newValue, '请输入新值。'],
      [reason.value.trim(), reason, '请填写修改理由。'],
      [evidence.title, title, '请填写证据标题。'],
      [evidence.url, url, '请填写公开证据 URL。'],
      [evidence.locator, locator, '请填写证据在来源中的具体位置。'],
    ];
    const missing = required.find(([provided]) => !provided);
    if (missing) return formError(missing[2], missing[1].disabled ? targetSelect : missing[1]);
    if (selection.values[field] === value) return formError('新值与原值相同，请填写需要校订的新值。', newValue);
    if (!/^https?:\/\//i.test(evidence.url) || !url.validity.valid) {
      return formError('请输入以 http:// 或 https:// 开头的公开证据 URL。', url);
    }

    try {
      const candidate = makeProposal(snapshot, { [selection.feature_id]: { properties: { [field]: value } } }, reason.value.trim(), [evidence]);
      const intake = createIssueIntake(candidate);
      proposal = candidate;
      byId('preview-target').textContent = featureLabel(selection);
      byId('preview-field').textContent = field;
      byId('preview-old').textContent = displayValue(selection.values[field]);
      byId('preview-new').textContent = value;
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
