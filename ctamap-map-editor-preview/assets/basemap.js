const MAX_REQUESTS = 4;
const VIEW_IDLE_MS = 120;
const REQUEST_TIMEOUT_MS = 15000;

function esri(service) {
  const url = `https://server.arcgisonline.com/ArcGIS/rest/services/${service}/MapServer`;
  return {
    tileUrl: coordinates => `${url}/tile/${coordinates.join('/')}`,
    maxZoom: 19,
    creditUrl: 'https://developers.arcgis.com/documentation/esri-and-data-attribution/',
    shortCredit: '© Esri · 数据来源',
  };
}

const sources = new Map([
  ['local', { label: '本地图' }],
  ['imagery', {
    label: 'Esri 卫星影像', ...esri('World_Imagery'),
    credits: 'Esri, Vantor, Earthstar Geographics, and the GIS User Community',
  }],
  ['topography', {
    label: 'Esri 地形图', ...esri('World_Topo_Map'),
    credits: 'Esri, HERE, Garmin, Intermap, increment P Corp., GEBCO, USGS, FAO, NPS, NRCAN, GeoBase, IGN, Kadaster NL, Ordnance Survey, Esri Japan, METI, Esri China (Hong Kong), © OpenStreetMap contributors, and the GIS User Community',
  }],
  ['sentinel', {
    label: '哨兵二号 2022（非商业）', maxZoom: 14,
    tileUrl: coordinates => `https://tiles.maps.eox.at/wmts/1.0.0/s2cloudless-2022_3857/default/GoogleMapsCompatible/${coordinates.join('/')}.jpg`,
    credit: [
      ['EOxCloudless', 'https://cloudless.eox.at/'], ' by ', ['EOX IT Services GmbH', 'https://eox.at/'],
      ' (Contains modified Copernicus Sentinel data 2022) · ',
      ['CC BY-NC-SA 4.0', 'https://cloudless.eox.at/license-non-commercial'],
    ],
  }],
  ['maptiler', {
    label: 'MapTiler 卫星', configuration: 'key', maxZoom: 19,
    tileUrl: ([z, y, x], { key }) => `https://api.maptiler.com/maps/satellite/256/${z}/${x}/${y}.jpg?key=${encodeURIComponent(key)}`,
    credit: [
      ['© MapTiler', 'https://www.maptiler.com/copyright/'], ' · ',
      ['© OpenStreetMap contributors', 'https://www.openstreetmap.org/copyright'],
    ],
  }],
  ['tianditu', {
    label: '天地图影像', configuration: 'key', minZoom: 1, maxZoom: 18,
    tileUrl: ([z, y, x], { key }) => {
      const params = new URLSearchParams({ SERVICE: 'WMTS', REQUEST: 'GetTile', VERSION: '1.0.0', LAYER: 'img',
        STYLE: 'default', TILEMATRIXSET: 'w', FORMAT: 'tiles', TILEMATRIX: z, TILEROW: y, TILECOL: x, tk: key });
      return `https://t0.tianditu.gov.cn/img_w/wmts?${params}`;
    },
    shortCredit: '© 天地图', creditUrl: 'https://www.tianditu.gov.cn/', credits: '© 国家地理信息公共服务平台 · 天地图',
  }],
  ['xyz', {
    label: '自定义 HTTPS XYZ', configuration: 'xyz', maxZoom: 19,
    tileUrl: ([z, y, x], { template }) => fillXYZ(template, z, y, x),
  }],
  ['none', { label: '关闭底图' }],
]);

const fillXYZ = (template, z, y, x) => template.replaceAll('{z}', z).replaceAll('{x}', x).replaceAll('{y}', y);

function validXYZ(template) {
  if (!/^https:\/\/[^/?#{}@]+[/?]/i.test(template) || /\s|\\/.test(template)) return false;
  if (!['{z}', '{x}', '{y}'].every(token => template.includes(token))) return false;
  if (/[{}]/.test(template.replace(/\{[zxy]\}/g, ''))) return false;
  try {
    const url = new URL(fillXYZ(template, 0, 0, 0));
    return url.protocol === 'https:' && !url.hash;
  } catch {
    return false;
  }
}

export const basemapOptions = Object.freeze(Array.from(sources, ([id, { label }]) => Object.freeze({ id, label })));

export function mountBasemap(widget, { worldSize, showControl, onChange }) {
  const element = (tag, className, parent = widget) => {
    const node = widget.ownerDocument.createElement(tag);
    node.className = className;
    parent.append(node);
    return node;
  };
  const backdrop = element('div', 'ctamap-tiles');
  backdrop.setAttribute('aria-hidden', 'true');
  let select;
  if (showControl) {
    select = element('select', 'ctamap-basemap-select');
    select.setAttribute('aria-label', '底图');
    for (const { id, label } of basemapOptions) {
      const option = element('option', '', select);
      option.value = id;
      option.textContent = label;
    }
    select.addEventListener('change', () => set(select.value));
  }
  const status = element('div', 'ctamap-basemap-status');
  status.setAttribute('role', 'status');
  status.hidden = true;
  const configure = element('button', 'ctamap-basemap-config');
  configure.type = 'button';
  configure.textContent = '配置底图';
  configure.hidden = true;
  configure.addEventListener('click', openConfiguration);
  const inlineCredit = element('div', 'ctamap-basemap-attribution ctamap-basemap-credit');
  inlineCredit.hidden = true;
  const attribution = element('details', 'ctamap-basemap-attribution');
  attribution.hidden = true;
  const creditSummary = element('summary', '', attribution);
  const creditLink = element('a', '', attribution);
  creditLink.target = '_blank';
  creditLink.rel = 'noopener noreferrer';
  const dialog = element('dialog', 'ctamap-basemap-dialog');
  dialog.addEventListener('close', () => {
    if (!dialog.open) dialog.replaceChildren();
  });

  const settings = new Map();
  const tiles = new Map();
  const halfWorld = worldSize / 2;
  let active = 'local';
  let queue = [], inFlight = 0, idleTimer = null, moving = false, lastView = null;

  function updateStatus() {
    const visible = Array.from(tiles.values());
    const loaded = visible.some(tile => tile.state === 'loaded');
    const failed = visible.length > 0 && visible.every(tile => tile.state === 'failed');
    const source = sources.get(active);
    widget.classList.toggle('ctamap-map--online-base', loaded);
    inlineCredit.hidden = !loaded || !source.credit;
    attribution.hidden = !loaded || Boolean(source.credit);
    let message = '';
    if (source.configuration && !settings.has(active)) message = '请配置图源';
    else if (failed) message = '底图暂时无法载入';
    else if (queue.length || inFlight) message = '正在加载底图…';
    if (status.textContent !== message) status.textContent = message;
    status.hidden = !message;
  }

  function removeTile(tile) {
    if (tile.state === 'loading') {
      clearTimeout(tile.timeout);
      tile.state = 'discarded';
      inFlight--;
      tile.image.removeAttribute('src');
    }
    tile.image?.remove();
  }

  function redrawSource() {
    const source = sources.get(active);
    for (const tile of tiles.values()) removeTile(tile);
    tiles.clear();
    queue = [];
    clearTimeout(idleTimer);
    idleTimer = null;
    lastView = null;
    attribution.open = false;
    inlineCredit.replaceChildren(...(source.credit || []).map(part => {
      if (typeof part === 'string') return part;
      const link = widget.ownerDocument.createElement('a');
      link.textContent = part[0];
      link.href = part[1];
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      return link;
    }));
    const credits = source.credits ?? settings.get(active)?.credits ?? '';
    creditSummary.textContent = source.shortCredit ?? credits;
    creditLink.textContent = credits;
    if (source.creditUrl) creditLink.href = source.creditUrl;
    else creditLink.removeAttribute('href');
    updateStatus();
    onChange();
  }

  function openConfiguration() {
    const id = active;
    const source = sources.get(id);
    if (!source.configuration || dialog.open) return;
    dialog.replaceChildren();
    const form = element('form', '', dialog);
    const title = element('h2', '', form);
    title.textContent = source.label;
    dialog.setAttribute('aria-label', `配置${source.label}`);
    const hint = element('p', '', form);
    const field = (label, type, maxLength, placeholder = '') => {
      const row = element('label', '', form);
      row.textContent = label;
      const input = element('input', '', row);
      input.type = type;
      input.required = true;
      input.maxLength = maxLength;
      input.placeholder = placeholder;
      input.autocomplete = 'off';
      input.spellcheck = false;
      return input;
    };
    const custom = source.configuration === 'xyz';
    hint.textContent = custom
      ? '仅支持 EPSG:3857（Web Mercator）、从北向南编号的 HTTPS XYZ 瓦片。请填写图源的署名和许可。'
      : '请填写有权使用此图源的访问密钥。密钥仅保留在当前页面，浏览器直接向图源请求。';
    const input = custom
      ? field('HTTPS 瓦片模板', 'text', 2048, 'https://example.org/{z}/{x}/{y}.png')
      : field('访问密钥', 'password', 512);
    const credits = custom ? field('署名和许可', 'text', 300) : null;
    const error = element('p', 'ctamap-basemap-config-error', form);
    error.setAttribute('role', 'alert');
    const actions = element('div', 'ctamap-basemap-dialog-actions', form);
    const cancel = element('button', '', actions);
    cancel.type = 'button';
    cancel.textContent = '取消';
    cancel.addEventListener('click', () => dialog.close());
    const submit = element('button', '', actions);
    submit.type = 'submit';
    submit.textContent = '应用';
    form.addEventListener('submit', event => {
      event.preventDefault();
      const value = input.value.trim();
      const text = credits?.value.trim();
      if (custom ? !validXYZ(value) || !text : !value) {
        error.textContent = custom ? '请输入含 {z}、{x}、{y} 的 HTTPS 模板，以及署名和许可。' : '请输入访问密钥。';
        return;
      }
      settings.set(id, custom ? { template: value, credits: text } : { key: value });
      input.value = '';
      dialog.close();
      redrawSource();
    });
    dialog.showModal();
  }

  function set(id) {
    const source = sources.get(id);
    if (!source) return false;
    if (id === active) return true;
    if (dialog.open) dialog.close();
    active = id;
    if (select) select.value = id;
    widget.dataset.basemap = id;
    configure.hidden = !source.configuration;
    redrawSource();
    if (source.configuration && !settings.has(id)) openConfiguration();
    return true;
  }

  function positionTile(tile) {
    if (!tile.image) return;
    const { x, y, width, height } = tile;
    tile.image.style.transform = `translate(${x}px, ${y}px)`;
    tile.image.style.width = `${width}px`;
    tile.image.style.height = `${height}px`;
  }

  function startTile(tile, source, configuration, priority) {
    const image = element('img', 'ctamap-tile', backdrop);
    tile.image = image;
    tile.state = 'loading';
    inFlight++;
    positionTile(tile);
    image.alt = '';
    image.hidden = true;
    image.decoding = 'async';
    image.fetchPriority = priority;
    image.referrerPolicy = active === 'xyz' ? 'no-referrer' : 'strict-origin-when-cross-origin';
    if (active === 'maptiler') image.crossOrigin = 'anonymous';
    const settle = state => {
      if (tile.state !== 'loading') return;
      clearTimeout(tile.timeout);
      tile.state = state;
      inFlight--;
      if (state === 'loaded') image.hidden = false;
      else {
        image.removeAttribute('src');
        image.remove();
        tile.image = null;
      }
      pump();
      updateStatus();
    };
    image.addEventListener('load', () => settle('loaded'), { once: true });
    image.addEventListener('error', () => settle('failed'), { once: true });
    tile.timeout = setTimeout(() => settle('failed'), REQUEST_TIMEOUT_MS);
    // Direct image loads leave caching and revalidation to the source's HTTP headers.
    image.src = source.tileUrl(tile.coordinates, configuration);
  }

  function pump() {
    if (moving || idleTimer !== null) return;
    const source = sources.get(active);
    const configuration = settings.get(active);
    while (queue.length && inFlight < MAX_REQUESTS) {
      const tile = queue.shift();
      startTile(tile, source, configuration, tile.priority);
    }
  }

  function pause() {
    moving = true;
    clearTimeout(idleTimer);
    idleTimer = null;
  }

  function render({ scale, viewport, toWorld, toScreen, interacting = false }) {
    const source = sources.get(active);
    const configuration = settings.get(active);
    if (!source.tileUrl || (source.configuration && !configuration)) return;
    const [left, top] = toWorld([0, 0]);
    const [width, height] = viewport;
    const view = [left, top, width, height, scale];
    const changed = !lastView || view.some((value, index) => value !== lastView[index]);
    if (interacting) pause();
    else if (moving || (changed && lastView)) {
      moving = false;
      clearTimeout(idleTimer);
      idleTimer = setTimeout(() => {
        idleTimer = null;
        pump();
      }, VIEW_IDLE_MS);
    }
    if (!changed) return;
    lastView = view;

    const zoom = Math.max(source.minZoom ?? 0, Math.min(source.maxZoom, Math.round(Math.log2(worldSize * scale / 256))));
    const gridSize = 2 ** zoom;
    const tileSize = worldSize / gridSize;
    const pixelSize = tileSize * scale;
    const [right, bottom] = toWorld(viewport);
    const firstColumn = Math.max(0, Math.floor((left + halfWorld) / tileSize));
    const lastColumn = Math.min(gridSize - 1, Math.ceil((right + halfWorld) / tileSize) - 1);
    const firstRow = Math.max(0, Math.floor((top + halfWorld) / tileSize));
    const lastRow = Math.min(gridSize - 1, Math.ceil((bottom + halfWorld) / tileSize) - 1);
    const visible = new Set();
    queue = [];
    for (let y = firstRow; y <= lastRow; y++) {
      for (let x = firstColumn; x <= lastColumn; x++) {
        const key = `${zoom}/${y}/${x}`;
        visible.add(key);
        let tile = tiles.get(key);
        if (!tile) {
          tile = { coordinates: [zoom, y, x], state: 'queued' };
          tiles.set(key, tile);
        }
        const [screenX, screenY] = toScreen([x * tileSize - halfWorld, y * tileSize - halfWorld]);
        tile.x = Math.round(screenX);
        tile.y = Math.round(screenY);
        tile.width = Math.round(screenX + pixelSize) - tile.x;
        tile.height = Math.round(screenY + pixelSize) - tile.y;
        tile.distance = (screenX + (pixelSize - width) / 2) ** 2 + (screenY + (pixelSize - height) / 2) ** 2;
        tile.priority = 'auto';
        if (tile.state === 'queued') queue.push(tile);
        else positionTile(tile);
      }
    }
    for (const [key, tile] of tiles) {
      if (visible.has(key)) continue;
      removeTile(tile);
      tiles.delete(key);
    }
    queue.sort((a, b) => a.distance - b.distance);
    if (queue.length) queue[0].priority = 'high';
    pump();
    updateStatus();
  }

  widget.dataset.basemap = active;
  return { set, render, pause, get: () => active };
}
