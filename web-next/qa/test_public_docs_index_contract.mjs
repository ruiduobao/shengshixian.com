/*
 * Documentation / discovery index contract for the refactor:
 *
 *   public/llms.txt                                   (LLM-facing site summary)
 *   /api/openapi.json                                 (Worker discovery doc; see below)
 *   public/api/schemas/v1/*.schema.json               (per-endpoint JSON schemas)
 *   public/sitemap.xml / sitemap-pages.xml / sitemap-data.xml
 *   robots.txt (Allow: / + Sitemap lines)
 *
 * The openapi document may live either as a static file (public/api/openapi.json
 * served by the Worker/Pages) or be produced by the Worker/API agent; when the
 * file is absent we also try the Worker discovery route so this test still adds
 * value once either path is implemented.  Missing artifacts SKIP with a reason;
 * ``CTAMAP_QA_STRICT_ARTIFACTS=1`` makes them hard failures.
 *
 * XML is validated with a tolerant regex parser (no external deps) that still
 * enforces a single <urlset> root, well-formed <url>/<loc> pairs and an absolute
 * https URL per entry.
 *
 * No network/browser; run: node --test qa/test_public_docs_index_contract.mjs
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, '..');
// ``CTAMAP_QA_PUBLIC_DIR`` lets QA self-verify against a synthetic fixture tree
// (root swap only; no schema check is relaxed).  Defaults to the real public/.
const PUBLIC_DIR = process.env.CTAMAP_QA_PUBLIC_DIR
  ? path.resolve(process.env.CTAMAP_QA_PUBLIC_DIR)
  : path.join(ROOT, 'public');
const DIST_DIR = process.env.CTAMAP_QA_DIST_DIR
  ? path.resolve(process.env.CTAMAP_QA_DIST_DIR)
  : path.join(ROOT, 'dist');
const STRICT = process.env.CTAMAP_QA_STRICT_ARTIFACTS === '1'
  || process.env.CTAMAP_QA_STRICT_ARTIFACTS === 'true';

// A file may be authored in public/ (source) and/or copied into dist/ (served).
function resolveServed(relPath) {
  const candidates = [path.join(PUBLIC_DIR, relPath), path.join(DIST_DIR, relPath)];
  for (const candidate of candidates) {
    if (fs.existsSync(candidate)) return candidate;
  }
  return null;
}

function gate(t, ok, reason) {
  if (ok) return true;
  if (STRICT) throw new Error(`STRICT: missing artifact - ${reason}`);
  t.skip(reason);
  return false;
}

// Minimal, dependency-free XML sanity checker for sitemap files.  Accepts both
// a plain <urlset> (url list) and a <sitemapindex> (index of child sitemaps);
// the site ships sitemap.xml as an index plus sitemap-pages/-data/-years as
// urlsets, so both shapes are valid at the top level.
function parseSitemap(text, label) {
  assert.ok(typeof text === 'string' && text.trim().length > 0, `${label} is empty`);
  assert.ok(/<\?xml\b/.test(text), `${label} must start with an XML declaration`);
  const urlset = (text.match(/<urlset\b/g) || []).length;
  const index = (text.match(/<sitemapindex\b/g) || []).length;
  assert.ok((urlset === 1) !== (index === 1),
    `${label} must have exactly one <urlset> or one <sitemapindex> root (urlset=${urlset}, index=${index})`);
  if (index === 1) {
    assert.ok(/<\/sitemapindex>\s*$/.test(text.trim()), `${label} must close </sitemapindex>`);
    const children = [...text.matchAll(/<sitemap>\s*<loc>([^<]+)<\/loc>/g)].map((m) => m[1].trim());
    assert.ok(children.length > 0, `${label} sitemap index has no <sitemap><loc> entries`);
    for (const child of children) {
      assert.match(child, /^https:\/\/[^\s]+$/, `${label} child sitemap must be an absolute https URL: ${child}`);
    }
    return children;
  }
  assert.ok(/<\/urlset>\s*$/.test(text.trim()), `${label} must close </urlset>`);
  const urls = [...text.matchAll(/<url>\s*<loc>([^<]+)<\/loc>/g)].map((m) => m[1].trim());
  assert.ok(urls.length > 0, `${label} has no <url><loc> entries`);
  for (const url of urls) {
    assert.match(url, /^https:\/\/[^\s]+$/, `${label} entry must be an absolute https URL: ${url}`);
  }
  const opens = (text.match(/<url>/g) || []).length;
  const closes = (text.match(/<\/url>/g) || []).length;
  assert.equal(opens, closes, `${label} <url> open/close mismatch (${opens} vs ${closes})`);
  return urls;
}

test('public/llms.txt exists in public/ or dist/ with non-empty content', (t) => {
  const filePath = resolveServed('llms.txt');
  if (!gate(t, filePath, 'llms.txt missing (docs agent pending: public/llms.txt not written)')) return;
  const text = fs.readFileSync(filePath, 'utf8');
  assert.ok(text.trim().length > 0, 'llms.txt must be non-empty');
  assert.ok(text.trim().length >= 200, `llms.txt looks too short (${text.trim().length} chars)`);
});

test('api/openapi.json parses and declares OpenAPI 3.x', (t) => {
  const filePath = resolveServed(path.join('api', 'openapi.json'));
  if (!gate(t, filePath, 'api/openapi.json missing (Worker/Docs agent has not published the discovery doc)')) return;
  const text = fs.readFileSync(filePath, 'utf8');
  let doc;
  try {
    doc = JSON.parse(text);
  } catch (error) {
    throw new Error(`api/openapi.json is not valid JSON: ${error.message}`);
  }
  assert.equal(typeof doc.openapi, 'string', 'openapi.json must declare a string "openapi" version');
  assert.match(doc.openapi, /^3\.\d+\.\d+$/, `openapi version must be 3.x.y, got ${doc.openapi}`);
  assert.equal(typeof doc.info?.title, 'string', 'openapi.json info.title missing');
  assert.equal(typeof doc.info?.version, 'string', 'openapi.json info.version missing');
  assert.ok(doc.paths && typeof doc.paths === 'object' && Object.keys(doc.paths).length > 0,
    'openapi.json paths must be a non-empty object');
});

test('public/api/schemas/v1/*.schema.json files parse as JSON objects', (t) => {
  const schemaDir = path.join(PUBLIC_DIR, 'api', 'schemas', 'v1');
  if (!gate(t, fs.existsSync(schemaDir), 'public/api/schemas/v1/ missing (schema agent pending)')) return;
  const files = fs.readdirSync(schemaDir).filter((name) => name.endsWith('.schema.json'));
  if (!gate(t, files.length > 0, 'public/api/schemas/v1/ contains no *.schema.json yet')) return;
  for (const name of files) {
    const full = path.join(schemaDir, name);
    let doc;
    try {
      doc = JSON.parse(fs.readFileSync(full, 'utf8'));
    } catch (error) {
      throw new Error(`${name} is not valid JSON: ${error.message}`);
    }
    assert.ok(doc && typeof doc === 'object' && !Array.isArray(doc), `${name} must be a JSON object schema`);
    // A JSON Schema normally carries a type or $schema/$id; require at least one marker.
    assert.ok(doc.type || doc.$schema || doc.$id || doc.properties || doc.oneOf || doc.anyOf,
      `${name} does not look like a JSON Schema (no type/$schema/$id/properties)`);
  }
});

test('sitemap.xml is well-formed and lists absolute https URLs', (t) => {
  const filePath = resolveServed('sitemap.xml');
  if (!gate(t, filePath, 'sitemap.xml missing (sitemap generation pending)')) return;
  parseSitemap(fs.readFileSync(filePath, 'utf8'), 'sitemap.xml');
});

test('sitemap-pages.xml / sitemap-data.xml parse when present', (t) => {
  const names = ['sitemap-pages.xml', 'sitemap-data.xml'];
  const found = names
    .map((name) => ({ name, filePath: resolveServed(name) }))
    .filter((entry) => entry.filePath);
  if (!gate(t, found.length > 0, 'sitemap-pages.xml / sitemap-data.xml missing (split sitemaps pending)')) return;
  for (const { name, filePath } of found) {
    parseSitemap(fs.readFileSync(filePath, 'utf8'), name);
  }
  // /years/ is a public index page linked from site navigation but was missing
  // from sitemap-pages.xml; keep it listed exactly once.
  const pagesFile = found.find((entry) => entry.name === 'sitemap-pages.xml');
  if (pagesFile) {
    const urls = parseSitemap(fs.readFileSync(pagesFile.filePath, 'utf8'), pagesFile.name);
    const yearsLocs = urls.filter((url) => /\/years\/$/.test(url));
    assert.equal(yearsLocs.length, 1, `sitemap-pages.xml must list /years/ exactly once, got ${yearsLocs.length}`);
  }
  if (found.length < names.length && STRICT) {
    const missing = names.filter((name) => !found.some((entry) => entry.name === name));
    throw new Error(`STRICT: missing split sitemap(s): ${missing.join(', ')}`);
  }
});

test('robots.txt allows crawling and references a sitemap', (t) => {
  const filePath = resolveServed('robots.txt');
  if (!gate(t, filePath, 'robots.txt missing (docs/robots agent pending)')) return;
  const text = fs.readFileSync(filePath, 'utf8');
  assert.match(text, /(^|\n)\s*User-agent:\s*\*/i, 'robots.txt must declare User-agent: *');
  assert.match(text, /(^|\n)\s*Allow:\s*\/\s*(\n|$)/i,
    'robots.txt must contain a bare "Allow: /" (crawl-all) directive');
  assert.match(text, /(^|\n)\s*Sitemap:\s*https?:\/\/[^\s]+/i,
    'robots.txt must reference at least one absolute Sitemap URL');
});

// ---- v4: discoverability, new endpoints, login removal ---------------------

const read = (rel) => fs.readFileSync(path.join(ROOT, rel), 'utf8');

test('llms.txt points at /api, OpenAPI, schemas and the new public endpoints', (t) => {
  const file = resolveServed('llms.txt');
  if (!gate(t, file, 'llms.txt missing')) return;
  const text = fs.readFileSync(file, 'utf8');
  for (const needle of [
    '/api/openapi.json', '/api/schemas/v1/index.json', '/api/index.json', 'GET /api',
    '/api/v1/regions', '/api/v1/events', '/api/v1/contributions', '/api/v1/review-queue',
    '/api/clues/public', '/api/files', '/api/download',
    'username', 'email', 'pending', 'triaged', 'adopted', 'rejected',
    'fromYear', 'toYear', 'cursor', 'featureId', 'code', '别名', '同码异地', '1949',
    'format=csv', 'format=geojson', 'gpkg', 'shp', 'kml', 'geojson',
    '人工终审', 'approved', 'review_auth_required', 'absence', 'duplicateCode',
    '403', '503', '400', '同源根相对', '访客写入', '仅在部署配置 D1', '其他主机',
    'display-only', 'displayOnlyCount', '1980–1989', '212', 'positioningForbidden', 'positioningAuthorized',
    "positioning.counts['display-only']", 'positioning.displayOnlyCount', '1954',
    '未标记的轮廓仍需结合当年来源核实',
  ]) {
    assert.ok(text.includes(needle), `llms.txt must cover ${needle}`);
  }
  assert.ok(!/review[^\n]{0,120}401|401[^\n]{0,120}review_auth_required/i.test(text),
    'llms.txt must not describe review-queue credential failures as 401');
  assert.ok(text.includes('免登录') || text.includes('无需登录'), 'llms.txt must state login-free submission');
  assert.ok(/Origin.*\$\{?ORIGIN|Origin: \$ORIGIN|Origin[`"].*部署 origin/i.test(text) || text.includes('Origin: $ORIGIN'),
    'llms.txt must document same-origin POST requirement (with a deploy-origin placeholder)');
  assert.ok(text.includes('ORIGIN="') || text.includes('{origin}') || text.includes('$ORIGIN'),
    'llms.txt examples should be origin-relative, not hardcoded to one deployment');
  assert.ok(/不承诺即时邮件|不承诺即时发信|不承诺.*邮件/.test(text), 'llms.txt must not promise mail delivery');
  assert.ok(!/\/login\/|\/api\/auth\b|githubLoginUrl/i.test(text), 'llms.txt must not expose retired login paths');
});

test('OpenAPI 3.1 covers public read, guest submit and protected review surfaces', (t) => {
  const file = path.join(ROOT, 'public', 'api', 'openapi.json');
  if (!gate(t, fs.existsSync(file), 'public/api/openapi.json missing')) return;
  const doc = JSON.parse(fs.readFileSync(file, 'utf8'));
  assert.match(String(doc.openapi), /^3\.1\.\d+$/, 'OpenAPI must be 3.1.x');
  const paths = doc.paths || {};
  assert.equal(doc.servers.length, 1, 'OpenAPI servers must only be the same-origin relative target');
  assert.equal(doc.servers[0].url, '/');
  assert.ok(!/https?:\/\//i.test(JSON.stringify(doc.servers)), 'OpenAPI servers must not name a canonical or other host');
  assert.match(doc.info.description, /未绑定|未配置/, 'OpenAPI must explain endpoints exist only when the deployment binds its dependencies');
  for (const phrase of ['503', '400', '403', 'review_auth_required', '其他主机']) {
    assert.ok(doc.info.description.includes(phrase), `OpenAPI deployment/delegation note missing ${phrase}`);
  }
  const index = JSON.parse(read('public/api/index.json'));
  for (const [route, operations] of Object.entries(paths)) {
    for (const method of Object.keys(operations)) {
      assert.ok(index.endpoints.some((entry) =>
        entry.method.toLowerCase() === method
        && (entry.path.split('?')[0] === route || entry.alias === route)),
      `${method.toUpperCase()} ${route} is missing from the discovery index`);
    }
  }
  const receipt = paths['/api/v1/contributions/{id}'].get.responses['200']
    .content['application/json'].schema;
  assert.ok(receipt.oneOf.some((schema) => schema.$ref === '#/components/schemas/EditorReceipt'));
  assert.deepEqual(Object.keys(doc.components.schemas.EditorReceipt.properties).sort(),
    ['createdAt', 'id', 'kind', 'status', 'updatedAt', 'version']);
  for (const p of [
    '/api/v1/regions', '/api/v1/events', '/api/v1/contributions', '/api/v1/contributions/{id}',
    '/api/v1/review-queue', '/api/v1/review-queue/{id}', '/api/v1/review-queue/{id}/advice',
    '/api/clues/public', '/api/clues', '/api/files', '/api/download', '/api/openapi.json',
    '/api/schemas/v1/index.json',
  ]) {
    assert.ok(paths[p], `OpenAPI missing path ${p}`);
  }
  const regions = paths['/api/v1/regions'].get;
  for (const header of ['X-CTAmap-Next-Cursor', 'X-CTAmap-Page-Complete', 'Link']) {
    assert.ok(regions.responses['200'].headers[header], `regions must document ${header}`);
  }
  const regionSchema = JSON.parse(read('public/api/schemas/v1/regions.schema.json'));
  const positioning = regionSchema.properties.regions.items.properties;
  assert.deepEqual(positioning.positioningStatus.enum, ['source-geometry', 'catalogue-only', 'display-only', 'unavailable']);
  const posSchema = regionSchema.properties.positioning;
  assert.deepEqual(Object.keys(posSchema.properties.counts.properties).sort(),
    ['catalogue-only', 'display-only', 'source-geometry', 'unavailable'],
    'positioning.counts must contain exactly the four state keys');
  assert.equal(Object.prototype.hasOwnProperty.call(posSchema.properties.counts.properties, 'displayOnlyCount'), false,
    'displayOnlyCount is a sibling of positioning.counts, not a key inside counts');
  assert.ok(posSchema.properties.displayOnlyCount, 'positioning.displayOnlyCount must be a top-level sibling');
  assert.match(posSchema.description, /positioning\.counts\['display-only'\]/);
  assert.match(posSchema.description, /positioning\.displayOnlyCount/);
  assert.match(posSchema.description, /noGeometryCount/);
  assert.match(posSchema.description, /1954/);
  assert.match(regionSchema.description, /1980–1989|1980-1989/);
  assert.match(regionSchema.description, /featureId/);
  assert.ok(regionSchema.description.includes('未标记的轮廓仍需结合当年来源核实'), 'regions schema must give user-facing scope for unmarked outlines');
  assert.ok(!/泛称|核清|do not generalize/i.test(JSON.stringify(regionSchema)), 'regions schema must use user-facing copy');
  assert.equal(positioning.positioningAuthorized.const, false);
  assert.match(read('docs/ai-open-api.md'), /positioningForbidden:true.*geometryAvailable:true/);
  for (const name of ['year', 'level', 'province', 'code', 'q', 'featureId', 'format', 'limit', 'cursor']) {
    assert.ok(regions.parameters.some((p) => p.name === name), `regions parameter ${name} documented`);
  }
  const events = paths['/api/v1/events'].get;
  for (const name of ['code', 'name', 'featureId', 'province', 'level', 'type', 'year', 'fromYear', 'toYear', 'limit', 'cursor']) {
    assert.ok(events.parameters.some((p) => p.name === name), `events parameter ${name} documented`);
  }
  const postClue = paths['/api/clues/public'].post;
  assert.ok(postClue, '/api/clues/public POST documented (anonymous guest message)');
  assert.ok(postClue.requestBody, 'POST /api/clues/public request body documented');
  assert.ok(postClue.parameters.some((p) => String(p.name).toLowerCase() === 'origin'),
    'POST /api/clues/public must document the same-origin Origin requirement');
  const postPrivate = paths['/api/clues'].post;
  assert.ok(postPrivate && postPrivate.requestBody, 'POST /api/clues multipart documented');
  const contributionPost = paths['/api/v1/contributions'].post;
  const req = contributionPost.requestBody.content['application/json'].schema;
  const compRef = String(req.$ref || '').split('/').pop();
  const reqSchema = doc.components.schemas[compRef];
  assert.ok(reqSchema.required.includes('username') && reqSchema.required.includes('email'),
    'contribution request requires username and email');
  assert.equal(Object.prototype.hasOwnProperty.call(reqSchema.properties, 'contact'), false,
    'retired free-text contact must not remain in the request schema');
  const gen = paths['/api/v1/contributions'].get;
  assert.ok(gen.parameters.some((p) => p.name === 'cursor'), 'contributions list documents cursor pagination');
  // Protected review endpoints require the dedicated bearer scheme; no admin/mail paths are exposed.
  for (const [p, method] of [['/api/v1/review-queue', 'get'], ['/api/v1/review-queue/{id}', 'get'], ['/api/v1/review-queue/{id}/advice', 'post']]) {
    const op = paths[p][method];
    assert.ok(JSON.stringify(op.security || []).includes('bearerAuth'), `${method} ${p} must require bearerAuth`);
    assert.equal(op.responses['401'], undefined, `${method} ${p} must not claim 401 for missing review credentials`);
    assert.ok(op.responses['403'], `${method} ${p} must document 403 for review credential failure`);
    assert.match(JSON.stringify(op.responses['403']), /ReviewAuthForbidden|review_auth_required/,
      `${method} ${p} 403 must identify review_auth_required`);
    assert.match(op.description || '', /403/, `${method} ${p} description must say 403`);
    assert.match(op.description || '', /review_auth_required/, `${method} ${p} description must name review_auth_required`);
    assert.ok(!/401/.test(op.description || ''), `${method} ${p} description must not claim 401`);
  }
  // Other genuinely protected routes keep their existing 401 contract.
  assert.ok(paths['/api/reviews'].get.responses['401'], '/api/reviews keeps its documented 401');
  assert.ok(paths['/api/proposals'].get.responses['401'], '/api/proposals keeps its documented 401');
  assert.ok(doc.components.securitySchemes.bearerAuth, 'bearerAuth scheme documented as dedicated reviewer authorization');
  const allPaths = Object.keys(paths).join('\n');
  assert.ok(!/\/api\/admin\/messages|\/api\/auth|\/login\//.test(allPaths),
    'OpenAPI must not expose login or admin/mail endpoints');
  // Every local $ref must resolve inside this document.
  const text = JSON.stringify(doc);
  for (const match of text.matchAll(/"\$ref":"#\/([^"]+)"/g)) {
    let node = doc;
    for (const part of match[1].split('/')) node = node && node[part];
    assert.ok(node !== undefined, `unresolved local $ref #/${match[1]}`);
  }
});

test('schema index lists every schema file and each new surface is described', (t) => {
  const pubSchemas = path.join(PUBLIC_DIR, 'api', 'schemas', 'v1');
  if (!gate(t, fs.existsSync(path.join(pubSchemas, 'index.json')), 'schema index missing')) return;
  const index = JSON.parse(fs.readFileSync(path.join(pubSchemas, 'index.json'), 'utf8'));
  const listed = new Set((index.schemas || []).map((entry) => entry.file));
  const files = fs.readdirSync(pubSchemas).filter((name) => name.endsWith('.schema.json'));
  for (const file of files) {
    assert.ok(listed.has(file), `schema index missing ${file}`);
    const doc = JSON.parse(fs.readFileSync(path.join(pubSchemas, file), 'utf8'));
    assert.ok(doc.$schema && doc.$id, `${file} must declare $schema and $id`);
  }
  assert.equal(listed.size, files.length, 'schema index must list every schema file exactly once');
  for (const entry of index.schemas) {
    assert.equal(entry.url, `/api/schemas/v1/${entry.file}`, `schema index ${entry.name} needs same-origin relative url`);
    assert.equal(new URL(entry.url, 'https://preview-isolation.invalid').origin, 'https://preview-isolation.invalid',
      `schema index ${entry.name} url must stay on the current origin`);
    assert.equal(entry.$id, `https://www.shengshixian.com/api/schemas/v1/${entry.file}`,
      `schema index ${entry.name} canonical $id must stay stable and unchanged`);
    assert.ok(fs.existsSync(path.join(pubSchemas, entry.file)), `schema index ${entry.file} must exist to fetch`);
  }
  for (const need of ['events.schema.json', 'regions.schema.json', 'clue-message-request.schema.json', 'clue-submission.schema.json', 'review-queue.schema.json', 'contribution-request.schema.json', 'contribution-response.schema.json']) {
    assert.ok(files.includes(need), `missing schema ${need}`);
  }
  const req = JSON.parse(fs.readFileSync(path.join(pubSchemas, 'contribution-request.schema.json'), 'utf8'));
  assert.ok(req.required.includes('username') && req.required.includes('email'));
  assert.equal('contact' in req.properties, false);
  const ev = JSON.parse(fs.readFileSync(path.join(pubSchemas, 'events.schema.json'), 'utf8'));
  assert.ok(JSON.stringify(ev).includes('provenNoAdministrativeChange'));
  const rg = JSON.parse(fs.readFileSync(path.join(pubSchemas, 'regions.schema.json'), 'utf8'));
  assert.ok(JSON.stringify(rg).includes('duplicateCodes'));
});

test('/api/index.json lists new endpoints and no login remnants', (t) => {
  const file = path.join(PUBLIC_DIR, 'api', 'index.json');
  if (!gate(t, fs.existsSync(file), 'public/api/index.json missing')) return;
  const index = JSON.parse(fs.readFileSync(file, 'utf8'));
  const paths = index.endpoints.map((entry) => entry.path);
  for (const suffix of ['/api/v1/regions', '/api/v1/events', '/api/clues/public', '/api/clues', '/api/v1/contributions', '/api/v1/review-queue']) {
    assert.ok(paths.some((p) => String(p).startsWith(suffix)), `index missing endpoint ${suffix}`);
  }
  const text = JSON.stringify(index);
  assert.ok(!/\/api\/auth|\/login\/|loginUrl|oauthUrl/i.test(text), 'index must not advertise login/OAuth endpoints');
  assert.ok(index.authentication && index.authentication.guestSubmit.includes('username'), 'authentication block documents mandatory guest contact');
  assert.equal(index.authentication.accountLogin.includes('retired'), true, 'account login documented as retired');
  // Machine discovery links are same-origin root-relative; canonical origin is identification only.
  for (const [key, expected] of [['docs', '/ai/'], ['llmsTxt', '/llms.txt'], ['openapi', '/api/openapi.json'], ['schemaIndex', '/api/schemas/v1/index.json']]) {
    assert.equal(index[key], expected, `index.${key} must be the same-origin root-relative path ${expected}`);
    assert.equal(new URL(index[key], 'https://preview-isolation.invalid').origin, 'https://preview-isolation.invalid',
      `index.${key} must resolve on the current deployment origin`);
  }
  assert.equal(index.canonicalOrigin, 'https://www.shengshixian.com', 'canonical origin stays an identifier');
  assert.match(JSON.stringify(index.originGuidance || {}), /仅用于识别|仅作识别/, 'canonical/test origins documented as identifiers only');
  assert.match(index.authentication.protectedReview, /403/, 'protected review must document 403');
  assert.match(index.authentication.protectedReview, /review_auth_required/, 'protected review must name review_auth_required');
  assert.ok(!/401/.test(index.authentication.protectedReview), 'protected review must not claim 401');
  assert.ok(!/401/.test(JSON.stringify(index.endpoints.filter((entry) => String(entry.path).startsWith('/api/v1/review-queue')))), 'review-queue index entries must not claim 401');
  for (const phrase of ['接口存在不等于', '503', '400', '403', 'review_auth_required', '访客写入', 'DB', '其他主机']) {
    assert.ok(text.includes(phrase), `index must explain deployment binding/cross-host boundary (${phrase})`);
  }
});

test('robots/sitemaps/docs/Ai.vue remove login guidance and expose machine docs', (t) => {
  const robots = resolveServed('robots.txt');
  if (!gate(t, robots, 'robots.txt missing')) return;
  const robotsText = fs.readFileSync(robots, 'utf8');
  assert.ok(!/Disallow:\s*\/login\//i.test(robotsText), 'robots.txt must not list retired /login/');
  assert.ok(!/\/api\/auth|需要登录/.test(robotsText), 'robots.txt must not describe account login');
  assert.match(robotsText, /Disallow:\s*\/api\/v1\/review-queue/i, 'robots.txt should mark protected review queue');
  const dataSitemap = resolveServed('sitemap-data.xml');
  if (dataSitemap) {
    const xml = fs.readFileSync(dataSitemap, 'utf8');
    for (const needle of ['/llms.txt', '/api/openapi.json', '/api/index.json', '/api/schemas/v1/index.json', 'https://www.shengshixian.com/api</loc>']) {
      assert.ok(xml.includes(needle), `sitemap-data.xml missing ${needle}`);
    }
  }
  const pagesSitemap = resolveServed('sitemap-pages.xml');
  if (pagesSitemap) {
    const xml = fs.readFileSync(pagesSitemap, 'utf8');
    assert.ok(!/\/login\//.test(xml), 'sitemap-pages.xml must not mention /login/');
  }
  const docs = read('docs/ai-open-api.md');
  for (const needle of ['/api/v1/regions', '/api/v1/events', '/api/v1/review-queue', 'username', 'email', '人工终审', 'format=csv', 'fromYear', 'display-only', 'displayOnlyCount', '1980–1989', "positioning.counts['display-only']", 'positioning.displayOnlyCount', '1954', '未标记的轮廓仍需结合当年来源核实']) {
    assert.ok(docs.includes(needle), `docs/ai-open-api.md missing ${needle}`);
  }
  assert.ok(!/\/login\/|\/api\/auth|GitHub 登录/.test(docs), 'docs/ai-open-api.md must not keep login guidance');
  const aiVue = read('src/views/Ai.vue');
  for (const needle of ['/api/v1/regions', '/api/v1/events', '/api/v1/review-queue', '/api/clues/public', 'username', 'email', '人工终审', 'format=csv', 'display-only', 'displayOnlyCount', '1980–1989', "positioning.counts['display-only']", 'positioning.displayOnlyCount', '1954', '未标记的轮廓仍需结合当年来源核实']) {
    assert.ok(aiVue.includes(needle), `Ai.vue missing ${needle}`);
  }
  assert.ok(!/\/api\/auth|GitHub 登录|\/login\/|loginHref/.test(aiVue), 'Ai.vue must not keep login guidance');
  // Review-queue auth is 403 review_auth_required; deployment caveat and relative-link discovery are documented.
  for (const [name, body] of [['docs', docs], ['Ai.vue', aiVue]]) {
    assert.ok(body.includes('403'), `${name} must document 403 for review-queue credentials`);
    assert.match(body, /review_auth_required/, `${name} must name review_auth_required`);
    assert.ok(!/未带合法凭据[^\n]{0,40}401|公开请求 401/.test(body), `${name} must not claim 401 for review-queue credentials`);
    for (const phrase of ['未绑定|未配置', '503', '400', '其他主机']) {
      assert.match(body, new RegExp(phrase), `${name} missing deployment/cross-host caveat (${phrase})`);
    }
  }
  assert.match(docs, /同源根相对/, 'docs must describe same-origin root-relative discovery links');
  assert.match(docs, /仅在部署配置 D1 `DB` 时接受/, 'docs must state guest writes are accepted only with a configured DB');
  for (const [name, body] of [['docs', docs], ['Ai.vue', aiVue], ['llms', read('public/llms.txt')], ['index', read('public/api/index.json')], ['openapi', read('public/api/openapi.json')]]) {
    assert.ok(!/不要泛称|均已核清|核清|泛称|do not generalize/i.test(body), `${name} must use user-facing copy without internal work phrasing`);
  }
  for (const [name, body] of [['docs', docs], ['Ai.vue', aiVue], ['llms', read('public/llms.txt')]]) {
    assert.ok(body.includes("positioning.counts['display-only']"), `${name} must name positioning.counts['display-only']`);
    assert.ok(body.includes('positioning.displayOnlyCount'), `${name} must name positioning.displayOnlyCount`);
    assert.ok(body.includes('positioning.noGeometryCount'), `${name} must explain positioning.noGeometryCount`);
    assert.ok(body.includes('1954'), `${name} must include the 1954 Jiangsu example`);
  }
});
