/*
 * V4 匿名编辑器回归（纯静态 + 纯函数，无浏览器、无网络、无构建）。
 * 覆盖：
 *   - GuestContact.vue 提供单一校验来源，用户名 1–60、邮箱 ≤254，原生 required/type=email；
 *   - AttributeEditor/TopologySubmit 去掉登录与 session/Access 依赖，POST 顶层带 username、email；
 *   - 回执走 GET /api/v1/contributions/:id，按提案 id 查状态；
 *   - 已采纳历史仍读 GET /api/proposals?year=&featureId=，无登录引导；
 *   - 联系方式不写 localStorage/sessionStorage、不进 URL、不进公开历史；
 *   - 草稿保存路径仍保留（保存/恢复/清除）；
 *   - 校验器行为与 guest-access 口径一致（保留名、控制字符、邮箱形态）。
 * Run: node --test qa/test_v4_guest_editor.mjs
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  DISPLAY_ONLY_PREFECTURE_BY_YEAR,
  DISPLAY_ONLY_PREFECTURE_TOTAL,
  DISPLAY_ONLY_PREFECTURE_YEARS,
  isDisplayOnlyPrefecture
} from '../src/atlas/displayCarriers.js';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const read = (rel) => fs.readFileSync(path.join(HERE, '..', rel), 'utf8');

const CONTACT_SRC = read('src/components/GuestContact.vue');
const ATTRIBUTE_SRC = read('src/editor/AttributeEditor.vue');
const TOPO_SUBMIT_SRC = read('src/editor/TopologySubmit.vue');
const TOPO_EDITOR_SRC = read('src/editor/TopologyEditor.vue');
const VIEW_EDITOR_SRC = read('src/views/Editor.vue');
const HISTORY_SRC = read('src/editor/ProposalHistory.vue');

function scriptSetupOf(source) {
  const blocks = [...source.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/g)];
  const setup = blocks.find((block) => /setup/.test(block[1]));
  assert.ok(setup, 'missing <script setup>');
  return setup[2];
}

function templateOf(source) {
  const start = source.indexOf('<template>');
  const end = source.lastIndexOf('</template>');
  return start >= 0 && end > start ? source.slice(start + '<template>'.length, end) : '';
}

// 注释允许解释“为什么不再用登录/为什么不入存储”，因此禁词只检查可执行代码与模板。
function stripComments(source) {
  return source
    .replace(/\/\*[\s\S]*?\*\//g, ' ')
    .replace(/^\s*\/\/[^\n]*$/gm, ' ')
    .replace(/\s\/\/[^\n]*$/gm, ' ');
}

function visibleText(template) {
  return template
    .replace(/<[^>]*>/g, ' ')
    .replace(/\{\{[\s\S]*?\}\}/g, ' ')
    .replace(/\s+/g, ' ')
    .trim();
}

// 用户可见文案里不允许出现请求地址、HTTP 状态或内部字段名。
const INTERNAL_COPY = [/rootVersion/, /\/api\/[a-z0-9/:-]+/i, /HTTP\s*\d+/, /native-?partial/i, /session/i];

test('GuestContact 是联系方式的单一校验来源，且不落盘、不改地址', () => {
  assert.match(CONTACT_SRC, /export function validateGuestContact\(/);
  assert.match(CONTACT_SRC, /GUEST_USERNAME_MAX = 60/);
  assert.match(CONTACT_SRC, /GUEST_EMAIL_MAX = 254/);
  assert.match(CONTACT_SRC, /GUEST_EMAIL_LOCAL_MAX = 64/);
  // 与 guest-access.mjs 同义：单个 @ + 点分域名
  assert.match(CONTACT_SRC, /EMAIL_RE =/);
  assert.match(CONTACT_SRC, /RESERVED_CJK_PREFIXES/);
  // 组件契约：v-model:username / v-model:email，可选 idPrefix
  assert.match(CONTACT_SRC, /defineProps\(\{/);
  assert.match(CONTACT_SRC, /idPrefix: \{ type: String, default: 'guest-contact' \}/);
  assert.match(CONTACT_SRC, /emit\('update:username'/);
  assert.match(CONTACT_SRC, /emit\('update:email'/);
  const template = templateOf(CONTACT_SRC);
  assert.match(template, /type="text"[\s\S]*required|required[\s\S]*type="text"/);
  assert.match(template, /type="email"/);
  assert.match(template, /autocomplete="email"/);
  assert.match(template, /:maxlength="GUEST_USERNAME_MAX"/);
  assert.match(template, /:maxlength="GUEST_EMAIL_MAX"/);
  // 邮箱输入有联系用途说明。
  assert.match(template, /私下联系|私下回复/);
  // 不得写入任何存储或改动地址栏（只看可执行代码，忽略注释解释）
  const contactCode = stripComments(CONTACT_SRC);
  assert.doesNotMatch(contactCode, /localStorage|sessionStorage|document\.cookie|history\.(push|replace)State|window\.location\./);
});

test('联系方式校验与 guest-access 口径一致', () => {
  // 主校验器在普通 <script> 里，单独提取（不依赖 Vue）。
  const plain = CONTACT_SRC.match(/<script>([\s\S]*?)<\/script>/);
  assert.ok(plain, 'GuestContact missing plain <script> validator block');
  const validatorSource = plain[1].replace(/^export\s+/gm, '');
  const validatorFactory = new Function(
    `"use strict";\n${validatorSource}\nreturn { validateGuestContact };`
  );
  const { validateGuestContact } = validatorFactory();

  const ok = validateGuestContact({ username: '张三', email: 'zhang@example.com' });
  assert.deepEqual(ok, { ok: true, username: '张三', email: 'zhang@example.com' });

  // 用户名：必填、1–60；普通空格允许（与后端 replace(/ /g,'') 口径一致），制表符/换行拒绝
  assert.equal(validateGuestContact({ username: '', email: 'a@b.cn' }).ok, false);
  assert.equal(validateGuestContact({ username: '   ', email: 'a@b.cn' }).ok, false);
  assert.equal(validateGuestContact({ username: 'a'.repeat(61), email: 'a@b.cn' }).ok, false);
  assert.equal(validateGuestContact({ username: 'a b', email: 'a@b.cn' }).ok, true);
  assert.equal(validateGuestContact({ username: 'a\u0009b', email: 'a@b.cn' }).ok, false);
  assert.equal(validateGuestContact({ username: 'a\nb', email: 'a@b.cn' }).ok, false);

  // 冒充站点/管理员的保留名被拒；普通机构/学术昵称放行
  for (const bad of [
    'CTAmap', 'ctamap官方', '官方账号', '管理员', '管理员小王', '站长', '审核员',
    'admin', 'Admin Team', 'the-admin', 'root', 'support', 'official', 'webmaster',
    '张三@example.com'
  ]) {
    assert.equal(validateGuestContact({ username: bad, email: 'a@b.cn' }).ok, false, bad);
  }
  for (const good of [
    '浙江大学历史地理团队', '地理信息系统研究者', 'XX工作组', '历史地理爱好者',
    'academic', 'webadmin notes', 'adminnotes', '李四'
  ]) {
    assert.equal(validateGuestContact({ username: good, email: 'a@b.cn' }).ok, true, good);
  }

  // 邮箱：形态校验、长度上限、控制字符
  for (const bad of ['', 'no-at-sign', 'a@b', 'a@@b.cn', 'a@b.cn x', 'a@\u0007b.cn']) {
    assert.equal(validateGuestContact({ username: '张三', email: bad }).ok, false, JSON.stringify(bad));
  }
  const longLocal = `${'a'.repeat(65)}@example.com`;
  assert.equal(validateGuestContact({ username: '张三', email: longLocal }).ok, false);
  // 超长邮箱（>254）整体拒绝；构造时先确认超限
  const tooLong = `${'a'.repeat(250)}@b.cn`;
  assert.ok(tooLong.length > 254, 'ultra-long email fixture must exceed 254');
  assert.equal(validateGuestContact({ username: '张三', email: tooLong }).ok, false);

  // 多余字段被丢弃，只返回 username/email
  const extra = validateGuestContact({ username: '张三', email: 'a@b.cn', phone: '123', token: 'x' });
  assert.deepEqual(Object.keys(extra).sort(), ['email', 'ok', 'username']);

  // 非对象输入不抛错
  assert.equal(validateGuestContact(null).ok, false);
  assert.equal(validateGuestContact([]).ok, false);
});

test('属性编辑器：无登录/session 依赖，提交带联系方式，回执按 id 查询', () => {
  const attributeCode = stripComments(ATTRIBUTE_SRC);
  assert.doesNotMatch(attributeCode, /sessionFetch|fetchSessionText|\/api\/session|sessionRequired|sessionUnavailable|sessionBlocked|retrySession|sessionMode|sessionAuth/);
  assert.doesNotMatch(attributeCode, /Access/);
  assert.match(ATTRIBUTE_SRC, /import GuestContact from '\.\.\/components\/GuestContact\.vue'/);
  assert.match(ATTRIBUTE_SRC, /import \{ validateGuestContact \} from '\.\.\/components\/GuestContact\.vue'/);
  assert.match(ATTRIBUTE_SRC, /const guestUsername = ref\(''\)/);
  assert.match(ATTRIBUTE_SRC, /const guestEmail = ref\(''\)/);

  // 提交：先本地校验联系方式，再 POST /api/proposals 且顶层带 username/email
  assert.match(ATTRIBUTE_SRC, /validateGuestContact\(\{ username: guestUsername\.value, email: guestEmail\.value \}\)/);
  assert.match(ATTRIBUTE_SRC, /请检查联系方式：/);
  const payload = ATTRIBUTE_SRC.match(/const payload = \{([\s\S]*?)\n  \}/);
  assert.ok(payload, 'submit payload block must exist');
  assert.match(payload[1], /username: contactCheck\.username/);
  assert.match(payload[1], /email: contactCheck\.email/);
  assert.match(ATTRIBUTE_SRC, /requestJson\('\/api\/proposals'/);

  // 回执：只按 id 查询公开状态
  assert.match(ATTRIBUTE_SRC, /\/api\/v1\/contributions\/\$\{encodeURIComponent\(key\)\}/);
  assert.match(ATTRIBUTE_SRC, /async function loadReceipt\(id\)/);
  assert.match(ATTRIBUTE_SRC, /async function retryReceipt\(\)/);
  assert.match(ATTRIBUTE_SRC, /loadReceipt\(proposal\.id\)/);

  // 已采纳历史仍从 /api/proposals GET 读取
  assert.match(ATTRIBUTE_SRC, /requestJson\(`\/api\/proposals\?\$\{params\.toString\(\)\}`/);

  // 草稿：保存/恢复/清除路径仍在，且草稿数据不含联系方式
  assert.match(ATTRIBUTE_SRC, /function saveDraft\(/);
  assert.match(ATTRIBUTE_SRC, /function restoreDraft\(/);
  assert.match(ATTRIBUTE_SRC, /function clearDraftManually\(/);
  const draftBlock = ATTRIBUTE_SRC.match(/function saveDraft\(\)[\s\S]*?\n\}/);
  assert.ok(draftBlock, 'saveDraft block must exist');
  assert.doesNotMatch(draftBlock[0], /username|email/i);

  // 联系方式不得进入地址栏
  const syncBlock = ATTRIBUTE_SRC.match(/function syncUrl\(\)[\s\S]*?\n\}/);
  assert.ok(syncBlock, 'syncUrl block must exist');
  assert.doesNotMatch(syncBlock[0], /guestUsername|guestEmail|username|email/i);

  // 模板本身也不得出现登录引导（提交请求除外，请求地址在 script 中）
  const template = templateOf(ATTRIBUTE_SRC);
  assert.match(template, /<GuestContact/);
  assert.match(template, /v-model:username="guestUsername"/);
  assert.match(template, /v-model:email="guestEmail"/);
  assert.match(template, /id-prefix="editor-contact"/);
  assert.doesNotMatch(template, /\/review\/|Access|请先登录|登录状态|会话/);
  assert.match(template, /匿名提交|无需登录/);
  const text = visibleText(template);
  for (const pattern of INTERNAL_COPY) {
    assert.doesNotMatch(text, pattern, `AttributeEditor visible copy leaks ${pattern}`);
  }
});

test('边界提交面板：匿名 POST /api/topology + 回执，无登录门', () => {
  assert.doesNotMatch(TOPO_SUBMIT_SRC, /sessionFetch|fetchSession|\/api\/session|Access|登录已过期|无提交权限/);
  assert.match(TOPO_SUBMIT_SRC, /import GuestContact from '\.\.\/components\/GuestContact\.vue'/);
  assert.match(TOPO_SUBMIT_SRC, /import \{ validateGuestContact \} from '\.\.\/components\/GuestContact\.vue'/);

  const payload = TOPO_SUBMIT_SRC.match(/const payload = \{([\s\S]*?)\n  \}/);
  assert.ok(payload, 'topology payload block must exist');
  assert.match(payload[1], /username: contact\.username/);
  assert.match(payload[1], /email: contact\.email/);
  assert.match(TOPO_SUBMIT_SRC, /fetch\('\/api\/topology'/);
  assert.match(TOPO_SUBMIT_SRC, /validateGuestContact\(\{ username: username\.value, email: email\.value \}\)/);
  assert.match(TOPO_SUBMIT_SRC, /\/api\/v1\/contributions\/\$\{encodeURIComponent\(key\)\}/);
  assert.match(TOPO_SUBMIT_SRC, /async function loadReceipt\(id\)/);

  // 冲突与草稿保留文案仍在
  assert.match(TOPO_SUBMIT_SRC, /相关地区已被其他提案更新/);
  assert.match(TOPO_SUBMIT_SRC, /草稿已保留/);

  const template = templateOf(TOPO_SUBMIT_SRC);
  assert.match(template, /<GuestContact/);
  assert.match(template, /v-model:username="username"/);
  assert.match(template, /v-model:email="email"/);
  assert.doesNotMatch(template, /\/review\/|Access|登录/);
  const text = visibleText(template);
  for (const pattern of INTERNAL_COPY) {
    assert.doesNotMatch(text, pattern, `TopologySubmit visible copy leaks ${pattern}`);
  }
});

function buildReceiptHarness(source, { labels, statusLabel, versionText }) {
  const script = scriptSetupOf(source);
  const declarations = [
    new RegExp(`^const ${labels} = \\{[^\\n]*\\n[\\s\\S]*?^\\}`, 'm'),
    ...[statusLabel, versionText, 'normalizeReceipt'].map(
      (name) => new RegExp(`^function ${name}\\([^\\n]*\\n[\\s\\S]*?^\\}`, 'm')
    )
  ].map((pattern) => {
    const match = script.match(pattern);
    assert.ok(match, `missing receipt declaration ${pattern}`);
    return match[0];
  });
  assert.match(templateOf(source), new RegExp(`\\b${versionText}\\(receipt\\.version\\)`));
  assert.match(templateOf(source), new RegExp(`\\b${statusLabel}\\(receipt\\.status\\)`));
  return new Function(`${declarations.join('\n')}
    return { normalizeReceipt, statusLabel: ${statusLabel}, versionText: ${versionText} };
  `)();
}

for (const [kind, source, names] of [
  ['attribute', ATTRIBUTE_SRC, {
    labels: 'RECEIPT_STATUS_LABELS', statusLabel: 'featureStatusLabel', versionText: 'receiptVersionText'
  }],
  ['topology', TOPO_SUBMIT_SRC, {
    labels: 'STATUS_LABELS', statusLabel: 'statusLabel', versionText: 'versionText'
  }]
]) {
  test(`${kind} 最小回执：审核状态、初始版本 0、正文与联系方式隔离`, () => {
    const { normalizeReceipt, statusLabel, versionText } = buildReceiptHarness(source, names);
    const id = 'q-123e4567-e89b-42d3-a456-426614174000';
    const createdAt = '2026-12-27T00:00:00Z';
    const updatedAt = '2026-12-27T01:00:00Z';
    const statuses = {
      pending: '待复核', advised: '已收到审核意见', approved: '已批准 · 待发布',
      rejected: '未采纳', adopted: '已发布'
    };
    for (const [status, label] of Object.entries(statuses)) {
      const payload = { id, status, kind, version: 0, createdAt, updatedAt };
      const parsed = normalizeReceipt({ ...payload, reason: '正文', email: 'test@example.com' });
      assert.deepEqual(parsed, payload);
      assert.equal(statusLabel(parsed.status), label);
      assert.equal(versionText(parsed.version), '0');
    }
    for (const version of [null, undefined, '', -1, 1.5]) {
      const parsed = normalizeReceipt({ id, status: 'pending', kind, version, createdAt, updatedAt });
      assert.equal(parsed.version, null);
      assert.equal(versionText(parsed.version), '—');
    }
    assert.equal(normalizeReceipt({ status: 'pending' }), null);
    assert.equal(normalizeReceipt([{ id }]), null);
  });
}

test('编辑器外壳与历史面板：匿名徽标、无登录引导、已采纳历史文案', () => {
  const viewCode = stripComments(VIEW_EDITOR_SRC);
  assert.doesNotMatch(viewCode, /sessionFetch|fetchSession|Access/);
  assert.match(VIEW_EDITOR_SRC, /匿名协作 · 无需登录/);

  // 边界编辑器保留根校验/精度提醒，只加匿名提示
  assert.match(TOPO_EDITOR_SRC, /匿名协作 · 无需登录/);
  assert.match(TOPO_EDITOR_SRC, /回执见提交面板/);

  // 历史面板：匿名只展示已采纳记录，模板无云端/本机与登录引导
  const historyTemplate = templateOf(HISTORY_SRC);
  assert.doesNotMatch(historyTemplate, /cloudMode|cloud-mode|云端|本机|请先登录|登录状态/);
  assert.match(historyTemplate, /已采纳/);
  assert.match(historyTemplate, /回执/);
  assert.doesNotMatch(historyTemplate, /\/api\//);
});

test('辅助展示面保护：212 个地级载体按 featureId+level+year 拒绝，同码普通单元不受影响', () => {
  assert.equal(DISPLAY_ONLY_PREFECTURE_TOTAL, 212);
  let total = 0;
  for (const year of DISPLAY_ONLY_PREFECTURE_YEARS) {
    const ids = DISPLAY_ONLY_PREFECTURE_BY_YEAR[year];
    total += ids.length;
    for (const featureId of ids) {
      const feature = { type: 'Feature', properties: { featureId, level: 'prefecture', year } };
      assert.equal(isDisplayOnlyPrefecture(feature), true, `${year} ${featureId}`);
      assert.equal(isDisplayOnlyPrefecture(feature.properties), true, `${year} props ${featureId}`);
    }
  }
  assert.equal(total, 212);

  const carrierId = DISPLAY_ONLY_PREFECTURE_BY_YEAR[1980][0];
  const carrier = { featureId: carrierId, level: 'prefecture', year: 1980, code: '110000', name: '北京市省级直辖辖域覆盖' };
  assert.equal(isDisplayOnlyPrefecture(carrier), true);

  // 同码反例：同年同层同代码但不同 featureId 的普通地级单元，绝不能被当成辅助展示面。
  const ordinarySameCode = { featureId: 'e'.repeat(64), level: 'prefecture', year: 1980, code: '110000', name: '普通地级单元' };
  assert.equal(isDisplayOnlyPrefecture(ordinarySameCode), false);
  assert.equal(isDisplayOnlyPrefecture({ ...carrier, featureId: 'e'.repeat(64) }), false);
  // 同 featureId 但年份/层级不符，同样不匹配。
  assert.equal(isDisplayOnlyPrefecture({ ...carrier, year: 1990 }), false);
  assert.equal(isDisplayOnlyPrefecture({ ...carrier, year: '1990' }), false);
  assert.equal(isDisplayOnlyPrefecture({ ...carrier, level: 'county' }), false);
  assert.equal(isDisplayOnlyPrefecture({ ...carrier, level: 'province' }), false);
  // 缺失或非法字段 fail closed：缺少 featureId/level/year 不匹配。
  assert.equal(isDisplayOnlyPrefecture({ level: 'prefecture', year: 1980 }), false);
  assert.equal(isDisplayOnlyPrefecture({ featureId: carrierId, year: 1980 }), false);
  assert.equal(isDisplayOnlyPrefecture({ featureId: carrierId, level: 'prefecture' }), false);
});

test('两个编辑器直接复用 isDisplayOnlyPrefecture，只拦列表/搜索/深链/选中/提交并保留原几何', () => {
  for (const [name, source] of [['AttributeEditor', ATTRIBUTE_SRC], ['TopologyEditor', TOPO_EDITOR_SRC]]) {
    assert.match(source, /import \{ isDisplayOnlyPrefecture \} from '\.\.\/atlas\/displayCarriers\.js'/, `${name} imports shared checker`);
    assert.match(source, /isDisplayOnlyPrefecture\(featureOrProperties\) === true/, `${name} calls shared checker`);
    // 不得复制注册表/按名称或代码猜测；不得过滤整个 features 数组。
    assert.doesNotMatch(source, /DISPLAY_ONLY_PREFECTURE_BY_YEAR|DISPLAY_ONLY_PREFECTURE_TOTAL/, `${name} must not inline registry`);
    assert.doesNotMatch(source, /features\.value = (list|clone\(result\))\.filter/, `${name} must keep original features geometry`);
  }

  // AttributeEditor：列表/搜索隐藏、选中/深链/自动选中拒绝、提交保护；features 仍保存完整列表。
  assert.match(ATTRIBUTE_SRC, /features\.value = list/);
  assert.match(ATTRIBUTE_SRC, /features\.value\.filter\(\(feature\) => !isDisplayOnlyCarrier\(feature\)\)/);
  assert.match(ATTRIBUTE_SRC, /if \(isDisplayOnlyCarrier\(feature\)\) \{[\s\S]{0,80}不能作为真实编辑目标/);
  assert.match(ATTRIBUTE_SRC, /isDisplayOnlyCarrier\(found\)/);
  assert.match(ATTRIBUTE_SRC, /isDisplayOnlyCarrier\(selectedFeature\.value\)/);
  assert.match(ATTRIBUTE_SRC, /不能作为真实编辑目标提交/);

  // TopologyEditor：搜索/深链/点击选中拒绝；共享边连带改动辅助面时提醒并阻止操作/提交。
  assert.match(TOPO_EDITOR_SRC, /original\.value = clone\(result\)/);
  assert.match(TOPO_EDITOR_SRC, /features\.value = clone\(result\)/);
  assert.match(TOPO_EDITOR_SRC, /!isDisplayOnlyCarrier\(f\) && \[f\.properties\?\.name/);
  assert.match(TOPO_EDITOR_SRC, /isDisplayOnlyCarrier\(current\)/);
  assert.match(TOPO_EDITOR_SRC, /target && isDisplayOnlyCarrier\(target\)/);
  assert.match(TOPO_EDITOR_SRC, /carrierIdsChanged\(before, next\)/);
  assert.match(TOPO_EDITOR_SRC, /carrierIdsChanged\(original\.value, features\.value\)/);
  assert.match(TOPO_EDITOR_SRC, /连带改变辅助展示面/);
});

test('TopologyEditor 共享边连带变更检测：仅辅助展示面被改时提示，普通单元改动不误报', () => {
  const script = scriptSetupOf(TOPO_EDITOR_SRC);
  const pick = (pattern, label) => {
    const match = script.match(pattern);
    assert.ok(match, `missing ${label}`);
    return match[0];
  };
  const idOfSrc = pick(/^const idOf = .*$/m, 'idOf');
  const helperSrc = pick(/^const isDisplayOnlyCarrier = .*$/m, 'isDisplayOnlyCarrier');
  const changedSrc = pick(/^function carrierIdsChanged\([\s\S]*?^\}/m, 'carrierIdsChanged');
  const factory = new Function(
    'isDisplayOnlyPrefecture',
    `"use strict";\n${idOfSrc}\n${helperSrc}\n${changedSrc}\nreturn { carrierIdsChanged };`
  );
  const { carrierIdsChanged } = factory(isDisplayOnlyPrefecture);

  const carrierId = DISPLAY_ONLY_PREFECTURE_BY_YEAR[1980][0];
  const carrier = {
    type: 'Feature',
    properties: { featureId: carrierId, level: 'prefecture', year: 1980, code: '110000', name: '北京市省级直辖辖域覆盖' },
    geometry: { type: 'Polygon', coordinates: [[[115, 39], [117, 39], [117, 41], [115, 41], [115, 39]]] }
  };
  const ordinary = {
    type: 'Feature',
    properties: { featureId: 'ordinary-shared-edge', level: 'prefecture', year: 1980, code: '110000', name: '普通地级单元' },
    geometry: { type: 'Polygon', coordinates: [[[117, 39], [119, 39], [119, 41], [117, 41], [117, 39]]] }
  };
  const before = [carrier, ordinary];
  // 原样或只改普通单元：不误报
  assert.deepEqual(carrierIdsChanged(before, JSON.parse(JSON.stringify(before))), []);
  const ordinaryEdited = JSON.parse(JSON.stringify(before));
  ordinaryEdited[1].geometry.coordinates[0][0][0] = 117.2;
  assert.deepEqual(carrierIdsChanged(before, ordinaryEdited), []);
  // 共享边连带把辅助展示面的点也改了：必须检出
  const linked = JSON.parse(JSON.stringify(before));
  linked[0].geometry.coordinates[0][1][0] = 117.2;
  assert.deepEqual(carrierIdsChanged(before, linked), [carrierId]);
  // 辅助展示面临时被移出 after：同样按连带变更检出（不静默丢弃）
  assert.deepEqual(carrierIdsChanged(before, [ordinary]), [carrierId]);
  // 同码普通单元不是辅助展示面，改它永不触发。
  const sameCodeOnly = [ordinary];
  const sameCodeEdited = JSON.parse(JSON.stringify(sameCodeOnly));
  sameCodeEdited[0].geometry.coordinates[0][0][0] = 117.3;
  assert.deepEqual(carrierIdsChanged(sameCodeOnly, sameCodeEdited), []);
});

