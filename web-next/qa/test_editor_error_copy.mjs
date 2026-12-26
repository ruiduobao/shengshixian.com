/*
 * Editor async error redaction regression (Node-only, no build, no browser).
 * Verifies the composed Editor.vue:
 * - keeps lazy load, 20s timeout config, loading UI and in-page retry;
 * - renders fixed Chinese error copy for generic and timeout failures;
 * - never exposes raw request URLs, stacks, module IDs, English timeout text or
 *   internal millisecond fields from props.error into the rendered UI;
 * - timeout recognition still matches Vue's English timeout message and Chinese 超时.
 * Run: node --test qa/test_editor_error_copy.mjs
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const SOURCE = fs.readFileSync(new URL('../src/views/Editor.vue', import.meta.url), 'utf8');
const LEAK_TOKENS = [
  'Failed to fetch', 'dynamically imported', 'Loading chunk', 'http://', 'https://',
  '127.0.0.1', '.js', 'TypeError', 'ReferenceError', 'Error:', 'stack', 'timed out',
  '20000', 'ms', 'AttributeEditor-abc123', 'TopologyEditor-abc123',
];

function collectText(node) {
  if (node == null) return '';
  if (typeof node === 'string' || typeof node === 'number') return String(node);
  if (Array.isArray(node)) return node.map(collectText).filter(Boolean).join(' ');
  if (typeof node === 'object') return collectText(node.children);
  return '';
}

function findNode(node, predicate) {
  if (!node || typeof node !== 'object') return null;
  if (Array.isArray(node)) {
    for (const item of node) {
      const found = findNode(item, predicate);
      if (found) return found;
    }
    return null;
  }
  if (predicate(node)) return node;
  return findNode(node.children, predicate);
}

function loadEditor() {
  const match = SOURCE.match(/<script setup>([\s\S]*?)<\/script>/);
  assert.ok(match, 'Editor.vue missing script setup');
  const script = match[1].replace(/^import[\s\S]*?from\s+['"][^'"]+['"];?[ \t]*$/gm, '');
  const asyncConfigs = [];
  const state = { reloads: 0, assigned: 0 };
  const windowMock = {
    location: {
      search: '',
      href: 'http://localhost/edit/',
      reload() { state.reloads += 1; },
      assign() { state.assigned += 1; },
    },
    addEventListener() {}, removeEventListener() {},
    confirm() { return true; },
  };
  const host = {
    defineAsyncComponent(config) { asyncConfigs.push(config); return { __asyncConfig: config }; },
    defineComponent(definition) { return definition; },
    h(tag, props, children) { return { tag, props: props || {}, children }; },
    onBeforeUnmount() {},
    ref(value) { return { value }; },
    window: windowMock,
    URL, URLSearchParams, console,
  };
  const context = vm.createContext(host);
  vm.runInContext(script, context, { filename: 'Editor.vue#script-setup' });
  return { asyncConfigs, state };
}

function renderError(config, error) {
  const component = config.errorComponent;
  assert.equal(typeof component.setup, 'function');
  const label = String(component.name || '').replace(/^EditorLoadError-/, '');
  const render = component.setup({ error });
  const vnode = render();
  return { label, vnode, text: collectText(vnode) };
}

function assertNoLeak(text, label) {
  for (const token of LEAK_TOKENS) {
    assert.equal(text.includes(token), false, `${label} leaked ${JSON.stringify(token)} in: ${text}`);
  }
}

test('Editor.vue keeps lazy load, 20s timeout config and loading UI', () => {
  const { asyncConfigs } = loadEditor();
  assert.equal(asyncConfigs.length, 2, 'expected AttributeEditor and TopologyEditor async configs');
  const labels = [];
  for (const config of asyncConfigs) {
    assert.equal(typeof config.loader, 'function');
    assert.equal(config.timeout, 20000);
    assert.equal(config.delay, 0);
    assert.equal(config.suspensible, false);
    assert.ok(config.loadingComponent);
    const loading = config.loadingComponent.setup()();
    const label = String(config.loadingComponent.name || '').replace(/^EditorLoading-/, '');
    labels.push(label);
    assert.ok(collectText(loading).includes(`正在加载${label}…`));
  }
  assert.deepEqual(labels, ['属性编辑器', '边界编辑器']);
  // source level: 20s kept as internal constant, banned legacy markup absent
  assert.match(SOURCE, /const EDITOR_LOAD_TIMEOUT_MS = 20000/);
  assert.match(SOURCE, /timeout: EDITOR_LOAD_TIMEOUT_MS/);
  assert.doesNotMatch(SOURCE, /view-error__detail|timed out|20000ms|加载失败（超过/);
  assert.doesNotMatch(SOURCE, /:\s*raw\b|\?\s*raw\b/);
});

test('generic chunk failure renders fixed Chinese copy without raw URL/stack/module details', () => {
  const { asyncConfigs } = loadEditor();
  const config = asyncConfigs[0];
  const err = new Error(
    'Failed to fetch dynamically imported module: http://127.0.0.1:4173/assets/AttributeEditor-abc123.js '
    + 'at editor.js:12 TypeError: boom stack 20000ms'
  );
  const { label, vnode, text } = renderError(config, err);
  assert.equal(label, '属性编辑器');
  assert.ok(text.includes('属性编辑器暂时未能加载，请稍后重试。'));
  assert.ok(text.includes('编辑器加载失败'));
  assertNoLeak(text, label);
  const retry = findNode(vnode, (node) => node.props && node.props['data-editor-retry']);
  assert.ok(retry, 'retry button must be rendered');
  assert.equal(retry.props['data-editor-retry'], label);
  assert.equal(collectText(retry), '重试加载');
});

test('timeout is recognized in English and Chinese but renders fixed copy without milliseconds', () => {
  const { asyncConfigs } = loadEditor();
  for (const config of asyncConfigs) {
    const label = String(config.errorComponent.name || '').replace(/^EditorLoadError-/, '');
    const cases = [
      new Error('Async component timed out after 20000ms.'),
      new Error('动态导入加载超时'),
      'chunk timeout while loading',
    ];
    for (const err of cases) {
      const { vnode, text } = renderError(config, err);
      assert.ok(text.includes(`${label}加载超时，请检查网络后重试。`), `timeout copy for ${label}: ${text}`);
      assert.ok(text.includes(`${label}暂时未能加载`));
      assertNoLeak(text, label);
      assert.equal(text.includes('20000'), false);
      assert.equal(text.includes('超过'), false);
      assert.ok(findNode(vnode, (node) => node.props && node.props['data-editor-retry']), 'retry button present');
    }
  }
});

test('plain string and object errors never reach rendered text; retry reloads page', () => {
  const { asyncConfigs, state } = loadEditor();
  const config = asyncConfigs[1];
  const rawString = 'import https://cdn.example.test/assets/TopologyEditor-abc123.js failed at line 9 20000ms';
  const { label, vnode, text } = renderError(config, rawString);
  assert.equal(label, '边界编辑器');
  assert.ok(text.includes('边界编辑器暂时未能加载，请稍后重试。'));
  assertNoLeak(text, label);
  const { text: objectText } = renderError(config, { message: 'TypeError: boom https://x.test/a.js', code: 'ERR' });
  assertNoLeak(objectText, label);
  assert.ok(objectText.includes('边界编辑器暂时未能加载，请稍后重试。'));
  const retry = findNode(vnode, (node) => node.props && node.props['data-editor-retry']);
  assert.ok(retry);
  retry.props.onClick();
  assert.equal(state.reloads, 1);
});
