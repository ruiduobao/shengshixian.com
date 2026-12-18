// 底图源：WGS84 / EPSG:3857 XYZ 瓦片（256px，standard z/y/x），无需私钥。
// 仅收录可遵守署名、referrer、CORS 与缓存要求的源；GCJ-02 偏移源不直接接入。
// 可选配置（构建时环境变量）：
// - VITE_ENABLE_EOX=true：启用 EOxCloudless（本机 localhost 仍默认启用，保持原约定）
// - VITE_ENABLE_ESRI_BASEMAPS=true：确认已获 Esri/ArcGIS 使用授权后启用 Esri 底图
const nasaAttribution = 'Imagery provided by NASA Global Imagery Browse Services (GIBS), NASA/GSFC/ESDIS.'
const nasaUrl = (layer, z, x, y) =>
  `https://gibs.earthdata.nasa.gov/wmts/epsg3857/best/${layer}/default/2024-07-01/GoogleMapsCompatible_Level9/${z}/${y}/${x}.jpg`

export function createSatelliteSources({
  hostname = globalThis.location?.hostname,
  env = import.meta.env
} = {}) {
  const enabled = name => env?.[name] === 'true' || env?.[name] === true
  const enableEox = hostname === '127.0.0.1' || hostname === 'localhost' || enabled('VITE_ENABLE_EOX')
  const enableEsri = enabled('VITE_ENABLE_ESRI_BASEMAPS')

  const eoxSources = [2024, 2018].map(year => ({
    id: `eox-s2cloudless-${year}`,
    label: `Sentinel-2 无云 ${year}（10米）`,
    attribution: `EOxCloudless https://cloudless.eox.at by EOX IT Services GmbH (Contains modified Copernicus Sentinel data ${year}) CC BY-NC-SA 4.0`,
    referrerPolicy: 'no-referrer',
    maxZoom: 14,
    url: (z, x, y) => `https://tiles.maps.eox.at/wmts/1.0.0/s2cloudless-${year}_3857/default/g/${z}/${y}/${x}.jpg`
  }))

  // OpenStreetMap：Referer 仅发送站点 origin；仅加载可视瓦片、不预取；依赖浏览器
  // HTTP 缓存（服务端 max-age/ETag），不加防缓存参数；署名链接到版权页。
  const osmSources = [
    {
      id: 'osm-de',
      label: 'OpenStreetMap 道路地图（德国镜像）',
      attribution: '© OpenStreetMap contributors · OpenStreetMap Deutschland (CC BY-SA 2.0)',
      attributionUrl: 'https://www.openstreetmap.org/copyright',
      referrerPolicy: 'origin',
      maxZoom: 19,
      url: (z, x, y) => `https://tile.openstreetmap.de/${z}/${x}/${y}.png`
    },
    {
      id: 'osm-standard',
      label: 'OpenStreetMap 道路地图（标准）',
      attribution: '© OpenStreetMap contributors',
      attributionUrl: 'https://www.openstreetmap.org/copyright',
      referrerPolicy: 'origin',
      maxZoom: 19,
      url: (z, x, y) => `https://tile.openstreetmap.org/${z}/${x}/${y}.png`
    }
  ]

  // Esri World Imagery/World Topo/Street/Hillshade：服务端 CORS *、无需密钥；
  // 使用须保留署名并按 Esri 条款取得相应授权，故仅在显式配置后启用。
  const esriUrl = (service, z, x, y) =>
    `https://server.arcgisonline.com/ArcGIS/rest/services/${service}/MapServer/tile/${z}/${y}/${x}`
  const esriSources = [
    {
      id: 'esri-world-imagery',
      label: 'Esri 高精卫星影像（World Imagery）',
      attribution: 'Source: Esri, Vantor, Earthstar Geographics, and the GIS User Community',
      attributionUrl: 'https://www.esri.com/en-us/arcgis/products/arcgis-living-atlas/mapping/basemaps',
      referrerPolicy: 'no-referrer',
      maxZoom: 19,
      url: (z, x, y) => esriUrl('World_Imagery', z, x, y)
    },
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

  const nasaSources = [
    {
      id: 'nasa-modis-terra',
      label: 'NASA MODIS Terra 真彩色（250米，2024-07-01）',
      attribution: nasaAttribution,
      referrerPolicy: 'no-referrer',
      maxZoom: 9,
      url: (z, x, y) => nasaUrl('MODIS_Terra_CorrectedReflectance_TrueColor', z, x, y)
    },
    {
      id: 'nasa-modis-aqua',
      label: 'NASA MODIS Aqua 真彩色（250米，2024-07-01）',
      attribution: nasaAttribution,
      referrerPolicy: 'no-referrer',
      maxZoom: 9,
      url: (z, x, y) => nasaUrl('MODIS_Aqua_CorrectedReflectance_TrueColor', z, x, y)
    }
  ]

  return [
    ...(enableEox ? eoxSources : []),
    ...osmSources,
    ...(enableEsri ? esriSources : []),
    ...nasaSources
  ]
}

export const satelliteSources = createSatelliteSources()
