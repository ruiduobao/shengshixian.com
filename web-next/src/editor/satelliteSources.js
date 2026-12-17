// NASA GIBS 影像按日提供；固定日期的覆盖范围以服务为准。
// EPSG:3857 WMTS 使用 XYZ 对应的层级、行、列顺序。
const attribution = 'Imagery provided by NASA Global Imagery Browse Services (GIBS), NASA/GSFC/ESDIS.'
const tileUrl = (layer, z, x, y) =>
  `https://gibs.earthdata.nasa.gov/wmts/epsg3857/best/${layer}/default/2024-07-01/GoogleMapsCompatible_Level9/${z}/${y}/${x}.jpg`

const hostname = globalThis.location?.hostname
const enableEox = hostname === '127.0.0.1' || hostname === 'localhost' ||
  import.meta.env?.VITE_ENABLE_EOX === 'true' || import.meta.env?.VITE_ENABLE_EOX === true

const eoxSources = [2024, 2018].map(year => ({
  id: `eox-s2cloudless-${year}`,
  label: `Sentinel-2 无云 ${year}（10米）`,
  attribution: `EOxCloudless https://cloudless.eox.at by EOX IT Services GmbH (Contains modified Copernicus Sentinel data ${year}) CC BY-NC-SA 4.0`,
  maxZoom: 14,
  url: (z, x, y) => `https://tiles.maps.eox.at/wmts/1.0.0/s2cloudless-${year}_3857/default/g/${z}/${y}/${x}.jpg`
}))

export const satelliteSources = [
  ...(enableEox ? eoxSources : []),
  {
    id: 'nasa-modis-terra',
    label: 'NASA MODIS Terra 真彩色（250米，2024-07-01）',
    attribution,
    maxZoom: 9,
    url: (z, x, y) => tileUrl('MODIS_Terra_CorrectedReflectance_TrueColor', z, x, y)
  },
  {
    id: 'nasa-modis-aqua',
    label: 'NASA MODIS Aqua 真彩色（250米，2024-07-01）',
    attribution,
    maxZoom: 9,
    url: (z, x, y) => tileUrl('MODIS_Aqua_CorrectedReflectance_TrueColor', z, x, y)
  }
]
