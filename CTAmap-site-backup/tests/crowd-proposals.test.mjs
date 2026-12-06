import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  collectDraftChanges, createIssueIntake, ISSUES_URL, makeProposal, parseSnapshot, readSnapshot, ZIGONG_EXAMPLE,
} from '../docs/.vuepress/public/crowd/proposals.mjs';

const { snapshot, changes, reason, evidence } = ZIGONG_EXAMPLE;
const [sample] = snapshot.features;
const sampleId = sample.feature_id;
const oldRef = '国函〔2005〕41号';
const newRef = '国函〔2005〕52号';

function buildSample() {
  return makeProposal(snapshot, changes, reason, evidence);
}

function proposalFromBody(body) {
  const match = body.match(/(?:^|\n)```json\n([\s\S]+?)\n```(?:\n|$)/);
  assert.ok(match, 'Issue body includes a complete fenced JSON payload');
  return JSON.parse(match[1]);
}

test('imports a local UTF-8 snapshot and exports only explicitly changed public attributes', async () => {
  const input = structuredClone(snapshot);
  const feature = input.features[0];
  feature.geometry = { type: 'Polygon', coordinates: [[110, 20]] };
  feature.source_path = 'private-source-path';
  feature.values.备注 = 'Unselected snapshot note';
  feature.values.private_phone = 'Unrelated private value';
  const file = new File(['\uFEFF', JSON.stringify(input)], 'snapshot.json');
  const parsed = await readSnapshot(file);
  assert.deepEqual(parsed.features[0], { ...sample, values: { ...sample.values, 备注: feature.values.备注 } });
  assert.deepEqual(makeProposal(parsed, changes, reason, evidence), buildSample());
  assert.deepEqual(Object.keys(buildSample().targets[0]), [
    'year', 'feature_id', 'old_geometry_sha256', 'old_values', 'new_values',
  ]);
  assert.deepEqual(buildSample().targets[0].old_values, { DOC_REF: oldRef });
  assert.deepEqual(buildSample().targets[0].new_values, { DOC_REF: newRef });
  assert.throws(() => makeProposal(parsed, { [sampleId]: { properties: { private_phone: null } } }, reason, evidence), /可编辑字段/);
  assert.throws(() => makeProposal(parsed, { [sampleId]: { properties: { doc_ref: newRef } } }, reason, evidence), /可编辑字段/);
  assert.throws(() => makeProposal(parsed, { [sampleId]: { properties: { DOC_REF: oldRef } } }, reason, evidence), /没有变更/);
  await assert.rejects(readSnapshot(new File([Uint8Array.of(0xff)], 'snapshot.json')), /UTF-8|utf-8/i);
});

test('batches the selected years of one entity and preserves null and native column spelling', () => {
  const earlier = { ...sample, feature_id: 'other-year', year: 2004, old_geometry_sha256: null,
    values: { DOC_REF: null, 备注: '可清空' } };
  const batchSnapshot = { ...snapshot, features: [earlier, sample] };
  const batchChanges = { [earlier.feature_id]: { properties: { DOC_REF: '补充文号', 备注: null } }, ...changes };
  const batch = makeProposal(batchSnapshot, batchChanges, reason, evidence);
  assert.deepEqual(batch.targets.map(target => target.year), [2006, 2004]);
  assert.deepEqual(batch.targets[1].old_values, { DOC_REF: null, 备注: '可清空' });
  assert.deepEqual(batch.targets[1].new_values, { DOC_REF: '补充文号', 备注: null });
  assert.throws(() => makeProposal({ ...snapshot, features: [sample, { ...earlier, entity_id: 'other-entity' }] },
    batchChanges, reason, evidence), /同一目录实体/);
  assert.throws(() => makeProposal({ ...snapshot, features: [sample, { ...earlier, year: sample.year }] },
    batchChanges, reason, evidence), /每个观测年/);
  assert.throws(() => parseSnapshot({ ...snapshot, features: [sample, sample] }), /要素 ID 重复/);
  assert.throws(() => makeProposal(snapshot, batchChanges, reason, evidence), /要素 ID 必须来自/);
});

test('collects drafted fields and rejects ineligible targets before asking for evidence', () => {
  const later = { ...sample, year: 2007, feature_id: 'later', values: { 备注: '原备注' } };
  const repeatedYear = { ...sample, feature_id: 'duplicate-year' };
  const unrelated = { ...later, year: 2008, feature_id: 'unrelated', entity_id: 'other-entity' };
  const parsed = parseSnapshot({ ...snapshot, features: [
    { ...sample, values: { ...sample.values, 备注: '原备注' } }, later, repeatedYear, unrelated,
  ] });
  const doc = { featureId: sampleId, field: 'DOC_REF', value: newRef };
  const note = { featureId: sampleId, field: '备注', value: '合并后的备注' };
  const laterNote = { ...note, featureId: later.feature_id };
  const draft = collectDraftChanges(parsed, [doc, note, { ...note, value: '新备注' }, laterNote]);
  const proposal = makeProposal(parsed, draft, reason, evidence);
  assert.deepEqual(proposal.targets[0].old_values, { DOC_REF: oldRef, 备注: '原备注' });
  assert.deepEqual(proposal.targets[0].new_values, { DOC_REF: newRef, 备注: '新备注' });
  assert.deepEqual(proposal.targets[1].new_values, { 备注: '合并后的备注' });
  assert.deepEqual(JSON.parse(createIssueIntake(proposal).json), proposal);
  assert.throws(() => collectDraftChanges(parsed, [doc, { ...doc, featureId: repeatedYear.feature_id }]), /每个观测年/);
  assert.throws(() => collectDraftChanges(parsed, [doc, { ...laterNote, featureId: unrelated.feature_id }]), /同一目录实体/);
  assert.throws(() => collectDraftChanges(parsed, [{ ...doc, featureId: 'elsewhere' }]), /同一份快照/);
  assert.throws(() => collectDraftChanges(parsed, [{ ...doc, field: '行政代码' }]), /可编辑字段/);
  assert.throws(() => collectDraftChanges(parsed, [{ ...doc, value: oldRef }]), /没有变更/);
});

test('rejects malformed, private or credential-bearing evidence URLs and non-public payload keys', () => {
  const invalidLinks = [
    'file:///F:/private.txt', 'https://name:password@www.gov.cn/a', 'https://www.gov.cn/a?access_token=secret',
    'https://www.gov.cn/a#access_token=secret', 'http://0x7f000001/a', 'https://documents.internal./a',
    'https://www.gov.cn/a?x-Amz-signature=secret', 'https://[::1]/a', 'https://www.gov.cn\\private',
  ];
  for (const url of invalidLinks) {
    assert.throws(() => makeProposal(snapshot, changes, reason, [{ ...evidence[0], url }]), /证据/);
  }
  assert.throws(() => makeProposal(snapshot, changes, reason, [{ ...evidence[0], local_path: 'private' }]), /证据字段/);
  assert.throws(() => createIssueIntake({ ...buildSample(), email: 'private@example.com' }), /提案字段/);
  assert.throws(() => makeProposal(snapshot, changes, reason, []), /1 至 10 条/);
});

test('prefills short JSON, switches by encoded URL length and provides a ZIP path for very long Issues', () => {
  const proposal = buildSample();
  const short = createIssueIntake(proposal);
  const url = new URL(short.url);
  assert.equal(short.mode, 'prefilled');
  assert.equal(url.pathname, '/ruiduobao/shengshixian.com/issues/new');
  assert.equal(url.searchParams.get('template'), 'ctamap-proposal.md');
  assert.equal(url.searchParams.get('title'), short.title);
  assert.deepEqual(proposalFromBody(url.searchParams.get('body')), proposal);
  assert.deepEqual(JSON.parse(short.json), proposal);
  assert.equal(new URL(ISSUES_URL).pathname, '/ruiduobao/shengshixian.com/issues');

  const long = createIssueIntake({ ...proposal, reason: '中文 % # & '.repeat(45).trim() });
  assert.equal(long.mode, 'manual');
  assert.deepEqual([...new URL(long.url).searchParams.keys()], ['template']);
  assert.equal(proposalFromBody(long.body).reason, JSON.parse(long.json).reason);
  assert.match(long.instructions, /粘贴标题和完整正文/);

  const manyTargets = Array.from({ length: 10 }, (_, index) => ({
    ...proposal.targets[0], year: 1990 + index, feature_id: `example-${index}`, new_values: { DOC_REF: '文'.repeat(3000) },
  }));
  const huge = createIssueIntake({ ...proposal, targets: manyTargets });
  assert.equal(huge.mode, 'manual');
  assert.match(huge.body, /ZIP/);
  assert.match(huge.instructions, /下载 JSON.*粘贴标题和正文/);
  assert.equal(huge.filename, 'ctamap-proposal.json');
  assert.deepEqual(JSON.parse(huge.json).targets, manyTargets);
});

const webRoot = fileURLToPath(new URL('../', import.meta.url));
const projectRoot = dirname(resolve(webRoot));
const officialCLI = join(webRoot, 'tools', 'ctamap', 'ctamap.py');
const baseline = resolve(process.env.CTAMAP_TEST_DB || join(projectRoot, 'CTAmap_时态区划系统_v1', 'data', 'ctamap.sqlite'));
const oldGeoPackage = resolve(process.env.CTAMAP_TEST_T2006_GPKG ||
  join(projectRoot, '06_output_gpkg_1949_1999', '2006', 'T2006_county.gpkg'));
const missingLocalInputs = !existsSync(baseline) || !existsSync(oldGeoPackage);

function python(...args) {
  return execFileSync(process.env.CTAMAP_TEST_PYTHON || 'python', ['-I', '-B', '-X', 'utf8', ...args], {
    cwd: webRoot, encoding: 'utf8', windowsHide: true,
  });
}

function cli(...args) {
  return JSON.parse(python(officialCLI, ...args));
}

function nativeRow(path) {
  return JSON.parse(python('-c', `
import hashlib, json, sqlite3, sys
from contextlib import closing
from pathlib import Path
with closing(sqlite3.connect(Path(sys.argv[1]).resolve().as_uri() + '?mode=ro', uri=True)) as conn:
    table, geom = conn.execute('SELECT table_name, column_name FROM gpkg_geometry_columns').fetchone()
    quote = lambda name: '"' + name.replace('"', '""') + '"'
    fid, doc, related, summary, blob = conn.execute(
        f'SELECT fid, DOC_REF, "关联文号", "沿革摘要", {quote(geom)} FROM {quote(table)} WHERE "区划码"=?',
        ('510302',),
    ).fetchone()
    print(json.dumps([fid, doc, related, summary, hashlib.sha256(blob).hexdigest()], ensure_ascii=False))
`, path));
}

test('JS submissions pass the formal Python reviewer and preserve real native and revision-1 reads', {
  skip: missingLocalInputs && 'Requires the CTAmap v1 baseline and pre-migration T2006 GeoPackage',
}, async t => {
  const workspace = mkdtempSync(join(projectRoot, '.crowd-tests-'));
  t.after(() => rmSync(workspace, { recursive: true, force: true }));
  const review = join(workspace, 'review.sqlite');
  let snapshotNumber = 0;
  const exportSnapshot = async (database, rev, ...ids) => {
    const output = join(workspace, `snapshot-${++snapshotNumber}.json`);
    cli('contribute', 'export', database, output, ...ids, '--revision', String(rev));
    return readSnapshot(new File([readFileSync(output)], 'snapshot.json'));
  };
  const accept = (proposal, expectedRevision) => {
    const file = join(workspace, `proposal-${expectedRevision}.json`);
    writeFileSync(file, createIssueIntake(proposal).json, { flag: 'wx' });
    const result = cli('contribute', 'import', review, file);
    assert.equal(result.imported, true);
    assert.deepEqual(cli('contribute', 'import', review, file), { ...result, imported: false });
    const diff = cli('contribute', 'diff', review, result.proposal_id);
    assert.equal(diff.review.decision, 'pending');
    assert.deepEqual(diff.changed_targets, []);
    for (const target of proposal.targets) assert.equal(diff.baseline_matches[target.feature_id], true);
    const accepted = cli('contribute', 'review', review, result.proposal_id, 'accept', '--note', '本地审核兼容测试');
    assert.equal(accepted.revision, expectedRevision);
    assert.equal(accepted.decision, 'accepted');
  };

  const realSnapshot = await exportSnapshot(baseline, 1, sampleId);
  assert.deepEqual(makeProposal(realSnapshot, changes, reason, evidence), buildSample());
  const real = realSnapshot.features[0];
  const originalRow = nativeRow(oldGeoPackage);
  assert.deepEqual(originalRow, [2679, oldRef, oldRef, real.values.沿革摘要, sample.old_geometry_sha256]);
  cli('contribute', 'prepare', baseline, review);
  accept(buildSample(), 2);

  const current = await exportSnapshot(review, 2, sampleId);
  assert.equal(current.features[0].values.DOC_REF, newRef);
  const crossRefs = makeProposal(current, { [sampleId]: { properties: {
    关联文号: newRef, 沿革摘要: real.values.沿革摘要.replaceAll(oldRef, newRef),
  } } }, reason, evidence);
  accept(crossRefs, 3);

  const idByYear = [1998, 1999].map(year => cli('--db', baseline, 'query', '--year', String(year), '--level', 'county',
    '--code', '420581', '--revision', '1').results[0].feature_id);
  const multi = await exportSnapshot(review, 3, ...idByYear);
  const localChanges = Object.fromEntries(multi.features.map(feature => [feature.feature_id,
    { properties: { 备注: `本地多目标兼容测试 T${feature.year}` } }]));
  const batch = makeProposal(multi, localChanges, '仅测试多年份同一实体接受', evidence);
  accept(batch, 4);
  const reviewedBatch = await exportSnapshot(review, 4, ...idByYear);
  for (const item of reviewedBatch.features) assert.equal(item.values.备注, localChanges[item.feature_id].properties.备注);

  assert.deepEqual(await exportSnapshot(review, 1, sampleId), realSnapshot);
  assert.deepEqual(await exportSnapshot(baseline, 1, sampleId), realSnapshot);
  const final = (await exportSnapshot(review, 4, sampleId)).features[0];
  assert.equal(final.values.DOC_REF, newRef);
  assert.equal(final.values.关联文号, newRef);
  assert.equal(final.values.沿革摘要, crossRefs.targets[0].new_values.沿革摘要);
  assert.equal(final.old_geometry_sha256, sample.old_geometry_sha256);

  for (const [rev, expected] of [[1, originalRow], [4, [2679, newRef, newRef, final.values.沿革摘要, sample.old_geometry_sha256]]]) {
    const output = join(workspace, `native-r${rev}`);
    cli('export', '--db', review, '--year', '2006', '--level', 'county', '--revision', String(rev),
      '--stable-ids', 'none', '--out', output);
    assert.deepEqual(nativeRow(join(output, 'T2006_county.gpkg')), expected);
  }
});
