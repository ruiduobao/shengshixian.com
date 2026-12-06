import { readFile, writeFile, realpath } from 'node:fs/promises';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { parseArgs } from 'node:util';
import { PROPERTIES_LIMIT, PROVINCE, UUID, encoder, geometryBody, record, sha256 } from '../src/protocol.mjs';

function assert(condition, message) {
  if (!condition) throw new Error(message);
}

function sql(value) {
  return `'${value.replaceAll("'", "''")}'`;
}

function canonical(value) {
  if (Array.isArray(value)) return `[${value.map(canonical).join(',')}]`;
  if (!record(value)) return JSON.stringify(value);
  return `{${Object.keys(value).sort().map((key) => `${JSON.stringify(key)}:${canonical(value[key])}`).join(',')}}`;
}

async function fileJson(file) {
  const bytes = await readFile(file);
  return { value: JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes)), sha: await sha256(bytes) };
}

async function catalogFiles(file) {
  const { value } = await fileJson(file);
  assert(value?.schemaVersion === 1 && ['demo', 'public'].includes(value.mode) && Array.isArray(value.years),
    'The catalog must declare schemaVersion 1 and mode demo or public.');
  const root = path.dirname(await realpath(file));
  const files = [];
  for (const group of value.years) {
    assert(Array.isArray(group.provinces), 'Each catalog year needs a provinces array.');
    for (const province of group.provinces) {
      assert(typeof province.url === 'string' && !path.isAbsolute(province.url) && !/[\\:?#]/.test(province.url),
        'Catalog links must be relative file paths.');
      const target = await realpath(path.resolve(root, province.url));
      const relative = path.relative(root, target);
      assert(relative && relative !== '..' && !relative.startsWith(`..${path.sep}`) && !path.isAbsolute(relative),
        'A catalog link points outside the authorized catalog directory.');
      files.push({ file: target, year: group.year, provinceCode: province.code, count: province.count,
        metadata: group.source ?? null });
    }
  }
  return files;
}

export async function baselineSql({ catalog, geojson, dataset, authorizePublic }) {
  assert(authorizePublic === true, 'Explicit --authorize-public is required.');
  assert(Boolean(catalog) !== Boolean(geojson), 'Provide exactly one of --catalog or --geojson.');
  assert(typeof dataset === 'string' && /^[a-zA-Z0-9][a-zA-Z0-9._-]{0,119}$/.test(dataset), 'Supply an explicit dataset release ID.');
  const files = catalog ? await catalogFiles(catalog) : [{ file: geojson }];
  const statements = [];
  const identities = new Set();
  const geometries = new Set();
  for (const source of files) {
    const { value, sha } = await fileJson(source.file);
    assert(value?.type === 'FeatureCollection' && Array.isArray(value.features), 'Expected a GeoJSON FeatureCollection.');
    if (source.count !== undefined) assert(value.features.length === source.count, 'Catalog feature count does not match.');
    if (source.metadata !== null && source.metadata !== undefined) {
      assert(record(source.metadata), 'Catalog source metadata must be an object.');
      const sourceMetadata = canonical(source.metadata);
      assert(encoder.encode(sourceMetadata).length <= PROPERTIES_LIMIT, 'Catalog source metadata exceeds the size limit.');
      statements.push(`INSERT INTO baseline_sources (dataset, source_sha256, metadata)
VALUES (${[dataset, sha, sourceMetadata].map(sql).join(', ')}) ON CONFLICT (dataset, source_sha256) DO UPDATE SET metadata = excluded.metadata
WHERE baseline_sources.metadata <> excluded.metadata;`);
    }
    for (const item of value.features) {
      const properties = item?.properties;
      assert(item?.type === 'Feature' && record(properties), 'Expected a GeoJSON Feature with properties.');
      const { year, featureId, provinceCode, entityId } = properties;
      assert(typeof item.id === 'string' && item.id === featureId && UUID.test(featureId), 'Feature id and properties.featureId must be the same lowercase UUID.');
      assert(Number.isSafeInteger(year) && year >= 1 && year <= 9999 && (source.year === undefined || year === source.year), 'Invalid feature year.');
      assert(typeof provinceCode === 'string' && PROVINCE.test(provinceCode) &&
        (source.provinceCode === undefined || source.provinceCode === provinceCode), 'Invalid feature provinceCode.');
      assert(entityId === undefined || entityId === null || (typeof entityId === 'string' && UUID.test(entityId)), 'Invalid optional entityId.');
      const key = `${year}/${featureId}`;
      assert(!identities.has(key), `Duplicate feature UUID in year ${key}.`);
      identities.add(key);
      const geometry = geometryBody(item.geometry);
      const geometryHash = await sha256(geometry);
      const originalProperties = canonical(properties);
      assert(encoder.encode(originalProperties).length <= PROPERTIES_LIMIT, 'Feature properties exceed the size limit.');
      const baselineHash = await sha256(canonical({ year, featureId, properties, geometry: JSON.parse(geometry) }));
      if (!geometries.has(geometryHash)) {
        statements.push(`INSERT INTO geometries (sha256, body) VALUES (${sql(geometryHash)}, ${sql(geometry)}) ON CONFLICT (sha256) DO NOTHING;`);
        geometries.add(geometryHash);
      }
      statements.push(`INSERT INTO features (year, id, province_code, properties, dataset, source_sha256, baseline_sha256, geometry_sha256)
VALUES (${year}, ${[featureId, provinceCode, originalProperties, dataset, sha, baselineHash, geometryHash].map(sql).join(', ')})
ON CONFLICT (year, id) DO UPDATE SET baseline_sha256 = excluded.baseline_sha256
WHERE features.baseline_sha256 <> excluded.baseline_sha256 OR features.source_sha256 <> excluded.source_sha256 OR features.dataset <> excluded.dataset;`);
    }
  }
  assert(identities.size > 0, 'No features were explicitly selected.');
  return { sql: `${statements.join('\n')}\n`, count: identities.size };
}

async function main() {
  const { values } = parseArgs({ options: {
    catalog: { type: 'string' }, geojson: { type: 'string' }, dataset: { type: 'string' },
    output: { type: 'string' }, 'authorize-public': { type: 'boolean' },
  } });
  assert(values.output?.endsWith('.seed.sql'), 'Provide --output with a new .seed.sql file.');
  const generated = await baselineSql({ ...values, authorizePublic: values['authorize-public'] });
  await writeFile(values.output, generated.sql, { encoding: 'utf8', flag: 'wx' });
  process.stdout.write(`Prepared ${generated.count} explicitly authorized feature snapshots.\n`);
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  main().catch((error) => {
    process.stderr.write(`${error.message}\n`);
    process.exitCode = 1;
  });
}
