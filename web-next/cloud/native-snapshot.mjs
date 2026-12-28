// 部署时注入已核对的只读目录。没有目录或基线变化时，交给原生处理器。
const anchors = ['native-features/index.json', '.native-features-manifest.json', '.native-features-full-scope-registry.json'];
const dirtyQuery = `SELECT EXISTS(SELECT 1 FROM topology_features)
  OR EXISTS(SELECT 1 FROM reviewed_attribute_patches)
  OR EXISTS(SELECT 1 FROM reviewed_overlay_clock WHERE data_version > 0) AS dirty`;

function lookup(url, catalog) {
  const q = url.searchParams;
  const year = q.get('year');
  if (url.pathname === '/api/native-features-meta') {
    if (!url.search) return [catalog.metaYear, 'meta'];
    if (q.size !== 2 || q.get('level') !== 'province' || !/^\d{4}$/.test(year)) return null;
    const body = catalog.metadata[year];
    if (!body || JSON.parse(body).rootVersion !== catalog.version) return null;
    return [catalog.metaYear, 'meta', body];
  }
  const kind = url.pathname === '/api/topology' ? 't'
    : ['/api/native-features', '/api/features'].includes(url.pathname) ? 'n' : null;
  const level = q.get('level');
  const province = q.get('province');
  if (!kind || q.size !== 3 || !/^\d{4}$/.test(year) || !/^(?:all|\d{6})$/.test(province)
      || !['province', 'prefecture', 'county'].includes(level)) return null;
  return [year, `${kind}/${year}/${level}/${province}`];
}

async function unchanged(env, pins) {
  if (pins.length !== anchors.length) return false;
  const [current, overlay, ...roots] = await Promise.all([
    env.DATA.head('native-features/updates/current.json'),
    env.DB.prepare(dirtyQuery).first(),
    ...anchors.map(async (key, i) => {
      const [name, bytes, etag] = pins[i];
      if (key !== name || !etag || !(bytes > 0)) return false;
      const obj = await env.DATA.head(key);
      return obj?.size === bytes && obj.etag === etag;
    }),
  ]);
  return current === null && overlay?.dirty === 0 && roots.every(Boolean);
}

export async function readNativeSnapshot(request, url, env) {
  const catalog = env.NATIVE_SNAPSHOT;
  if (!catalog || !['GET', 'HEAD'].includes(request.method) || request.headers.has('Range')
      || ['authorization', 'cookie', 'cf-access-jwt-assertion', 'proxy-authorization'].some(k => request.headers.has(k))
      || !/^[a-f0-9]{64}$/.test(catalog.registry) || catalog.registry !== env.NATIVE_FULL_SCOPE_REGISTRY_SHA256
      || !/^[a-f0-9]{64}$/.test(catalog.version)) return null;
  let object;
  try {
    const match = lookup(url, catalog);
    if (!match) return null;
    const [year, key, metadata] = match;
    if (!Object.hasOwn(catalog.years, year)) return null;
    const row = JSON.parse(catalog.years[year])[key];
    if (!row) return null;
    const [index, offset, length, headerIndex, hash] = row;
    const [name, size, etag] = catalog.objects[index];
    if (![offset, length, size].every(Number.isSafeInteger) || offset < 0 || length < 1 || offset + length > size
        || !name || !etag || !/^[a-f0-9]{64}$/.test(hash)) return null;
    const headers = new Headers(catalog.headers[headerIndex]);
    if (!headers.get('content-type')?.startsWith('application/json')
        || (!key.startsWith('t/') && headers.get('x-ctamap-root-version') !== catalog.version)) return null;
    if (!await unchanged(env, catalog.pins)) return null;
    headers.set('Cache-Control', 'private, no-store');
    headers.set('X-CTAmap-Snapshot', catalog.version.slice(0, 8));
    if (metadata) {
      headers.set('X-CTAmap-Nationwide-For-Year', 'true');
      return new Response(request.method === 'HEAD' ? null : metadata, { headers });
    }
    object = await env.SNAPSHOT_BUCKET.get(name, { range: { offset, length } });
    if (!object || object.etag !== etag || object.size !== size
        || object.range?.offset !== offset || object.range?.length !== length) {
      await object?.body?.cancel();
      return null;
    }
    headers.set('ETag', `"${hash}"`);
    if (request.method === 'HEAD') await object.body.cancel();
    // 返回原始 JSON 流，让外层处理条件请求、跨域与传输压缩。
    return new Response(request.method === 'HEAD' ? null : object.body.pipeThrough(new DecompressionStream('gzip')), { headers });
  } catch {
    if (object?.body && !object.body.locked) await object.body.cancel().catch(() => {});
    return null;
  }
}
