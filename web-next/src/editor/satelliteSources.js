// 底图源：WGS84 / EPSG:3857 XYZ 瓦片（256px，standard z/y/x），无需私钥。
// 仅收录可遵守署名、referrer、CORS 与缓存要求的源；GCJ-02 偏移源（如高德）只在
// 瓦片显示采样层做视觉对齐（见 satelliteDatum.js 与 AtlasBasemap.vue），
// 不改动 WGS84 边界/拓扑/提交存储。
// 可选配置（构建时环境变量）：
// - VITE_ENABLE_EOX=true：启用 EOxCloudless（本机 localhost 仍默认启用，保持原约定）
// - VITE_ENABLE_ESRI_BASEMAPS=true：确认已获 Esri/ArcGIS 使用授权后启用 Esri 底图
// - VITE_ENABLE_GEOVIS_BASEMAP=true：确认服务端已配置 BASEMAP_GEOVIS_TOKEN 且获授权后启用星图底图
// - VITE_ENABLE_JILIN_BASEMAP=true：确认服务端已配置 BASEMAP_JILIN_MK/BASEMAP_JILIN_TK 且获授权后启用吉林底图
// 星图/吉林默认隐藏：公开发布记录显示服务端未配置受信凭据时固定 503，避免用户选择后大量失败。
const NASA_ATTRIBUTION = 'Imagery provided by NASA Global Imagery Browse Services (GIBS), NASA/GSFC/ESDIS.'
const nasaUrl = (layer, z, x, y) =>
  `https://gibs.earthdata.nasa.gov/wmts/epsg3857/best/${layer}/default/2024-07-01/GoogleMapsCompatible_Level9/${z}/${y}/${x}.jpg`
const esriUrl = (service, z, x, y) =>
  `https://server.arcgisonline.com/ArcGIS/rest/services/${service}/MapServer/tile/${z}/${y}/${x}`

const ESRI_WORLD_IMAGERY = {
  id: 'esri-world-imagery',
  label: 'Esri 高精卫星影像（World Imagery）',
  attribution: 'Source: Esri, Vantor, Earthstar Geographics, and the GIS User Community',
  attributionUrl: 'https://www.esri.com/en-us/arcgis/products/arcgis-living-atlas/mapping/basemaps',
  referrerPolicy: 'no-referrer',
  maxZoom: 19,
  url: (z, x, y) => esriUrl('World_Imagery', z, x, y)
}
// 常用公开 XYZ 模板（仅浏览器 img 正常 GET，不跳转/不加鉴权或代理）：是否在线可用由
// 真实 GET 测试确认，失效时在面板内简短提示并保留当前源。坐标基准按实测：Google 与
// Esri 同瓦片对齐（WGS84）；高德卫星瓦片相对 Esri 同瓦片实测存在 GCJ-02 偏移，故显式
// 声明 datum:'gcj02'，只在瓦片显示层做对齐。
const GOOGLE_SATELLITE = {
  id: 'google-satellite',
  label: 'Google 卫星影像',
  attribution: 'Imagery © Google',
  attributionUrl: 'https://www.google.com/maps',
  referrerPolicy: 'no-referrer',
  maxZoom: 19,
  url: (z, x, y) => `https://mt1.google.com/vt/lyrs=s&x=${x}&y=${y}&z=${z}`
}
const AMAP_SATELLITE = {
  id: 'amap-satellite',
  label: '高德卫星影像',
  attribution: '© 高德地图（AMap）',
  attributionUrl: 'https://www.amap.com/',
  referrerPolicy: 'no-referrer',
  maxZoom: 18,
  url: (z, x, y) => `https://webst01.is.autonavi.com/appmaptile?style=6&x=${x}&y=${y}&z=${z}`
}

// ---- Atlas 底图源（/atlas/ 同地图）----
// 仅接入用户指定模板，不猜补额外图源；已有其它图源在 createAtlasSatelliteSources 中保留。
// 全部由浏览器直接 GET（公开地址或同站 /api/basemap/...），不含任何密钥/token/mk/tk，
// 也不做代理；星图/吉林的 server-only 凭据由同站服务端注入。
const ATLAS_GOOGLE_SATELLITE = {
  id: 'google-satellite',
  label: 'Google 卫星影像',
  attribution: 'Imagery © Google',
  attributionUrl: 'https://www.google.com/maps',
  referrerPolicy: 'no-referrer',
  maxZoom: 19,
  datum: 'wgs84',
  url: (z, x, y) => `https://mt0.google.com/vt/lyrs=s&hl=en&x=${x}&y=${y}&z=${z}`
}

// Bing 影像使用 quadkey（q），不是普通 x/y/z 路径：z-1..0 逐位拼接，
// x 位贡献 1、y 位贡献 2（与 Bing Maps 瓦片编号一致）。
export function bingQuadkey(x, y, z) {
  let q = ''
  for (let level = z; level > 0; level--) {
    const mask = 1 << (level - 1)
    let digit = 0
    if (x & mask) digit += 1
    if (y & mask) digit += 2
    q += digit
  }
  return q
}

const ATLAS_BING_SATELLITE = {
  id: 'bing-satellite',
  label: 'Bing 卫星影像',
  attribution: '© Microsoft Bing Maps',
  attributionUrl: 'https://www.bing.com/maps',
  referrerPolicy: 'no-referrer',
  maxZoom: 19,
  datum: 'wgs84',
  url: (z, x, y) => `https://ecn.t3.tiles.virtualearth.net/tiles/a${bingQuadkey(x, y, z)}.jpeg?g=1`
}

const ATLAS_GEOVIS_SATELLITE = {
  id: 'geovis-satellite',
  label: '星图卫星影像（Geovis）',
  attribution: '星图影像（Geovis）',
  referrerPolicy: 'no-referrer',
  maxZoom: 19,
  datum: 'wgs84',
  url: (z, x, y) => `/api/basemap/geovis/${z}/${x}/${y}`
}

const ATLAS_JILIN_SATELLITE = {
  id: 'jilin-satellite',
  label: '吉林卫星影像（Jilin）',
  attribution: '吉林影像（Jilin）',
  referrerPolicy: 'no-referrer',
  maxZoom: 19,
  datum: 'wgs84',
  url: (z, x, y) => `/api/basemap/jilin/${z}/${x}/${y}`
}

const ATLAS_PRIMARY_SOURCES = [
  ATLAS_GOOGLE_SATELLITE,
  { ...ESRI_WORLD_IMAGERY, datum: 'wgs84', available: true },
  ATLAS_BING_SATELLITE,
  { ...AMAP_SATELLITE, datum: 'gcj02', available: true }
]

// 需要同站服务端注入凭据的图源：默认隐藏，只有显式配置构建时门禁才进入菜单。
// 服务端凭据配置与授权情况以发布记录及服务端环境为准，本门禁不替代可用性探测。
const ATLAS_SERVER_GATED_SOURCES = [
  { source: ATLAS_GEOVIS_SATELLITE, envKey: 'VITE_ENABLE_GEOVIS_BASEMAP' },
  { source: ATLAS_JILIN_SATELLITE, envKey: 'VITE_ENABLE_JILIN_BASEMAP' }
]

const createEoxSources = () => [2024, 2018].map(year => ({
  id: `eox-s2cloudless-${year}`,
  label: `Sentinel-2 无云 ${year}（10米）`,
  attribution: `EOxCloudless https://cloudless.eox.at by EOX IT Services GmbH (Contains modified Copernicus Sentinel data ${year}) CC BY-NC-SA 4.0`,
  referrerPolicy: 'no-referrer',
  maxZoom: 14,
  url: (z, x, y) => `https://tiles.maps.eox.at/wmts/1.0.0/s2cloudless-${year}_3857/default/g/${z}/${y}/${x}.jpg`
}))

// OpenStreetMap：Referer 仅发送站点 origin；仅加载可视瓦片、不预取；依赖浏览器
// HTTP 缓存（服务端 max-age/ETag），不加防缓存参数；署名链接到版权页。
// 默认优先标准瓦片服务（对国内用户更可用），德国镜像保留为手动备选。
const createOsmSources = () => [
  {
    id: 'osm-standard',
    label: 'OpenStreetMap 道路地图（标准）',
    attribution: '© OpenStreetMap contributors',
    attributionUrl: 'https://www.openstreetmap.org/copyright',
    referrerPolicy: 'origin',
    maxZoom: 19,
    url: (z, x, y) => `https://tile.openstreetmap.org/${z}/${x}/${y}.png`
  },
  {
    id: 'osm-de',
    label: 'OpenStreetMap 道路地图（德国镜像）',
    attribution: '© OpenStreetMap contributors · OpenStreetMap Deutschland (CC BY-SA 2.0)',
    attributionUrl: 'https://www.openstreetmap.org/copyright',
    referrerPolicy: 'origin',
    maxZoom: 19,
    url: (z, x, y) => `https://tile.openstreetmap.de/${z}/${x}/${y}.png`
  }
]

// Esri World Imagery/World Topo/Street/Hillshade：服务端 CORS *、无需密钥；
// 使用须保留署名并按 Esri 条款取得相应授权，故仅在显式配置后启用（World Imagery
// 同时供编辑页默认直接使用）。
const createEsriSources = () => [
  ESRI_WORLD_IMAGERY,
  {
    id: 'esri-world-topo',
    label: 'Esri 地形道路地图（World Topo）',
    attribution: 'Sources: Esri, HERE, Garmin, Intermap, increment P Corp., GEBCO, USGS, FAO, NPS, NRCAN, GeoBase, IGN, Kadaster NL, Ordnance Survey, Esri Japan, METI, Esri China (Hong Kong), (c) OpenStreetMap contributors, and the GIS User Community',
    referrerPolicy: 'no-referrer',
    maxZoom: 13,
    url: (z, x, y) => esriUrl('World_Topo_Map', z, x, y)
  },
  {
    id: 'esri-world-street',
    label: 'Esri 道路地图（World Street）',
    attribution: 'Sources: Esri, HERE, Garmin, USGS, Intermap, INCREMENT P, NRCan, Esri Japan, METI, Esri China (Hong Kong), Esri Korea, Esri (Thailand), NGCC, (c) OpenStreetMap contributors, and the GIS User Community',
    referrerPolicy: 'no-referrer',
    maxZoom: 13,
    url: (z, x, y) => esriUrl('World_Street_Map', z, x, y)
  },
  {
    id: 'esri-world-hillshade',
    label: 'Esri 地形晕渲（World Hillshade）',
    attribution: 'Sources: Esri, Vantor, Airbus DS, USGS, NGA, NASA, CGIAR, N Robinson, NCEAS, NLS, OS, NMA, Geodatastyrelsen, Rijkswaterstaat, GSA, Geoland, FEMA, Intermap, and the GIS user community',
    referrerPolicy: 'no-referrer',
    maxZoom: 16,
    url: (z, x, y) => esriUrl('Elevation/World_Hillshade', z, x, y)
  }
]

const createNasaSources = () => [
  {
    id: 'nasa-modis-terra',
    label: 'NASA MODIS Terra 真彩色（250米，2024-07-01）',
    attribution: NASA_ATTRIBUTION,
    referrerPolicy: 'no-referrer',
    maxZoom: 9,
    url: (z, x, y) => nasaUrl('MODIS_Terra_CorrectedReflectance_TrueColor', z, x, y)
  },
  {
    id: 'nasa-modis-aqua',
    label: 'NASA MODIS Aqua 真彩色（250米，2024-07-01）',
    attribution: NASA_ATTRIBUTION,
    referrerPolicy: 'no-referrer',
    maxZoom: 9,
    url: (z, x, y) => nasaUrl('MODIS_Aqua_CorrectedReflectance_TrueColor', z, x, y)
  }
]

export function createSatelliteSources({
  hostname = globalThis.location?.hostname,
  env = import.meta.env
} = {}) {
  const enabled = name => env?.[name] === 'true' || env?.[name] === true
  const enableEox = hostname === '127.0.0.1' || hostname === 'localhost' || enabled('VITE_ENABLE_EOX')
  const enableEsri = enabled('VITE_ENABLE_ESRI_BASEMAPS')
  return [
    ...(enableEox ? createEoxSources() : []),
    ...createOsmSources(),
    ...(enableEsri ? createEsriSources() : []),
    ...createNasaSources()
  ]
}

// 编辑页图源：在 Atlas 既有图源结果之上把 Esri/Google/高德直接 XYZ 三家前置，按 id 排除
// 重复项；其余图源沿用现有配置，不另建图源系统。三家均无需 Key/域配置即可选择。
export function createEditorSatelliteSources({
  hostname = globalThis.location?.hostname,
  env = import.meta.env
} = {}) {
  const base = createSatelliteSources({ hostname, env })
  const primary = [
    { ...ESRI_WORLD_IMAGERY, datum: 'wgs84', available: true },
    { ...GOOGLE_SATELLITE, datum: 'wgs84', available: true },
    { ...AMAP_SATELLITE, datum: 'gcj02', available: true }
  ]
  const seen = new Set(primary.map(source => source.id))
  const rest = base.filter(source => !seen.has(source.id)).map(source => ({ ...source, datum: 'wgs84', available: true }))
  return [...primary, ...rest]
}

// Atlas 图源：沿用既有源列表与默认首项（本机 EOX / 线上 OSM 标准，可继续关闭底图），
// 再把用户指定且既有列表缺失的卫星源追加到菜单尾部，按 id 去重；星图/吉林只有显式
// 配置门禁后才追加，不改变编辑页工厂与默认行为。
export function createAtlasSatelliteSources({
  hostname = globalThis.location?.hostname,
  env = import.meta.env
} = {}) {
  const enabled = name => env?.[name] === 'true' || env?.[name] === true
  const base = createSatelliteSources({ hostname, env })
  const seen = new Set(base.map(source => source.id))
  const added = ATLAS_PRIMARY_SOURCES.filter(source => !seen.has(source.id))
  const gated = ATLAS_SERVER_GATED_SOURCES
    .filter(({ envKey }) => enabled(envKey))
    .map(({ source }) => source)
    .filter(source => !seen.has(source.id))
  return [...base, ...added, ...gated]
}

export const satelliteSources = createSatelliteSources()
export const atlasSatelliteSources = createAtlasSatelliteSources()
export const editorSatelliteSources = createEditorSatelliteSources()
