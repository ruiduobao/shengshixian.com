/*
 * Public copy hygiene regressions for ordinary-user pages (adapted to master).
 * Synthetic static checks only; no network/browser/data.
 * Run: node --test qa/test_public_copy_hygiene.mjs
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const read = (rel) => fs.readFileSync(path.join(HERE, '..', rel), 'utf8');
const templateOf = (source) => {
  const start = source.indexOf('<template>');
  const end = source.lastIndexOf('</template>');
  return start >= 0 && end > start ? source.slice(start + '<template>'.length, end) : '';
};
const visibleText = (template) => template
  .replace(/<[^>]*>/g, ' ')
  .replace(/\{\{[\s\S]*?\}\}/g, ' ')
  .replace(/\s+/g, ' ')
  .trim();

const PUBLIC_INTERNAL_TERMS = [
  /rootVersion/,
  /scope\.availableYears/,
  /\bscope\b/i,
  /\/api\/[a-z-]+/i,
  /native-annual/i,
  /R1\/R2|R1 仅作|R2 仅作|溯源标识/,
  /接口未返回|接口返回|接口路径|字段无效/,
  /基底统计|00 ?载体|实际绘图|为记录总数中的子集/,
  /局部覆盖|仅声明范围|当前版本仅声明|根版本|覆盖合同|覆盖标记/,
  /HTTP\s*\d+/,
];

function assertPublicTemplate(name, source, extra = []) {
  const template = templateOf(source);
  assert.ok(template, `${name} template must exist`);
  const text = visibleText(template);
  for (const pattern of [...PUBLIC_INTERNAL_TERMS, ...extra]) {
    assert.doesNotMatch(text, pattern, `${name} template exposes internal copy: ${pattern}`);
  }
  return template;
}

test('Guide and Download templates avoid API names, source-batch paths, and internal labels', () => {
  const guide = read('src/views/Guide.vue');
  assertPublicTemplate('Guide.vue', guide, [/CTAmap_1949_2026_R1|CTAmap_1949_1979_R1|NULL 几何/]);
  assert.match(guide, /地图年份以页面目录为准/);
  assert.match(guide, /可下载年份与范围以页面实际提供范围为准/);
  assert.match(guide, /不提供简化版/);
  assert.match(guide, /团队修订后的原始精度/);

  const downloads = read('src/views/Downloads.vue');
  const downloadsTemplate = assertPublicTemplate('Downloads.vue', downloads);
  assert.match(downloadsTemplate, /实际可下载|当前可下载年份|本页显示/);
  assert.doesNotMatch(downloads, /溯源标识：|版本标注：|file\.sourceVersion|复制失败：\$\{|\(HTTP \$\{|下载信息加载失败，请重试（|全部年度清单读取失败：|下载年份暂不可用：/);
  assert.match(downloads, /下载服务暂不可用，请稍后重试。/);
  assert.match(downloads, /下载年份暂不可用，请稍后重试。/);
  assert.match(downloads, /全部年度清单读取失败，请稍后重试。/);
});

test('Batch download and Editor surfaces keep friendly copy without provenance or raw error detail', () => {
  const batch = read('src/components/BatchDownload.vue');
  const batchTemplate = assertPublicTemplate('BatchDownload.vue', batch, [/真实四层整包|R1\/R2|溯源标识/]);
  assert.match(batchTemplate, /暂不提供下载链接/);
  assert.doesNotMatch(batch, /file\.sourceVersion|溯源 \$\{|本机研究预览/);
  assert.match(batch, /本机预览/);

  const editor = read('src/views/Editor.vue');
  assert.doesNotMatch(editor, /view-error__detail|timed out|20000ms|加载失败（超过/);
});

test('Attribute editor exposes friendly state copy and filters internal warnings', () => {
  const source = read('src/editor/AttributeEditor.vue');
  const template = assertPublicTemplate('AttributeEditor.vue', source, [/属性身份|数据版本：|边界画布：|native partial|仅声明范围|不宣称全国|局部\/预览/]);
  assert.doesNotMatch(source, /原精度要素根元数据|原精度要素根元数据无效|未使用概览简化数据|年度目录接口返回|提案历史接口返回|提交接口返回|未指定省份.*featureId/);
  assert.match(source, /const publicNativeWarnings = computed/);
  assert.match(source, /function scopeLabelOf/);
  assert.match(template, /属性来自原精度数据|属性来自\{\{ nativeContractLabel \}\}数据/);
  assert.match(template, /当前仅提供部分范围的数据，未覆盖全国|当前范围数据完整/);
  assert.match(template, /可用范围：/);
  assert.match(template, /publicNativeWarnings/);
  assert.match(source, /部分附加信息格式异常，已忽略。/);
  // 匿名协作（无登录）：展示新编辑器可用状态与联系方式校验提示，不再依赖会话服务文案。
  assert.match(template, /匿名提交|无需登录/);
  assert.match(source, /匿名协作 · 待复核/);
  assert.match(source, /validateGuestContact\(/);
  assert.match(source, /请检查联系方式/);
  assert.match(source, /GuestContact/);
  assert.doesNotMatch(source, /sessionRequired|sessionUnavailable|retrySession|fetchSessionText/);
});

test('Topology editor/submit/API copy avoids raw HTTP and protocol details', () => {
  const editor = read('src/editor/TopologyEditor.vue');
  assertPublicTemplate('TopologyEditor.vue', editor);
  assert.match(editor, /当前仅提供 \$\{only\} 年数据/);
  assert.match(editor, /暂不可用/);
  assert.doesNotMatch(editor, /当前可用原始精度年份|不在可用列表/);

  const submit = read('src/editor/TopologySubmit.vue');
  assertPublicTemplate('TopologySubmit.vue', submit);
  assert.doesNotMatch(submit, /提交失败（HTTP|HTTP \$\{response\.status\}/);
  assert.match(submit, /请稍后重试/);
  assert.match(submit, /当前草稿已保留/);

  const api = read('src/editor/topologyApi.js');
  assert.doesNotMatch(api, /HTTP \$\{|GeoJSON 格式不正确/);
  assert.match(api, /地图数据暂时未能加载，请重试。/);
  assert.match(api, /地图数据格式不正确，请重试。/);
});

test('Atlas and Compare keep precise scope limits without exposing protocol jargon', () => {
  const atlas = read('src/views/Atlas.vue');
  const atlasTemplate = assertPublicTemplate('Atlas.vue', atlas);
  assert.match(atlas, /PARTIAL_COVERAGE_NOTE = '当前仅提供部分范围的数据，未覆盖全国'/);
  assert.match(atlas, /function publicFailureText/);
  assert.match(atlas, /function publicWarnings/);
  assert.match(atlas, /当前结果未确认为原始精度。/);
  assert.match(atlas, /当前显示原始坐标/);
  assert.match(atlasTemplate, /精度说明/);
  assert.doesNotMatch(atlas, /R1 仅作溯源标识|沿用早期溯源批次 R1|接口返回的原始坐标|未指定省份，无法按 featureId 定位/);
  assert.doesNotMatch(atlasTemplate, /<span>geometry<\/span>|review\.field \}\}<\/code>/);

  const compare = read('src/views/Compare.vue');
  assertPublicTemplate('Compare.vue', compare);
  assert.match(compare, /function publicCompareWarnings/);
  assert.match(compare, /CONTRACT_INVALID_NOTE = '当前数据信息不完整，暂时无法加载'/);
  assert.match(compare, /CONTRACT_CONFLICT_NOTE = '当前数据信息不一致，暂时无法加载'/);
  assert.match(compare, /地图数据已更新，请重新加载/);
  assert.match(compare, /当前结果未确认为原始精度。/);
  assert.doesNotMatch(compare, /接口未返回完整覆盖标记|原始精度数据校验未通过（年度\/层级\/省码\/精度）|接口返回完整覆盖标记（缺少 rootVersion）/);
});
