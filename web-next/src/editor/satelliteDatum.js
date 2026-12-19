// 卫星瓦片显示层的坐标基准转换。
//
// 编辑画布和边界数据始终使用 WGS84（EPSG:4326）：本模块只参与瓦片取图与显示
// 采样，绝不修改要素坐标、拓扑计算或提交存储。只有图源显式声明 datum: 'gcj02'
// 时才在瓦片显示层按 GCJ-02 做视觉对齐；WGS84 图源（含 Esri World Imagery、Google）
// 保持常规 Web Mercator 采样，不套用偏移。
const MAX_MERCATOR_LAT = 85.0511287798066
const GCJ_A = 6378245.0
const GCJ_EE = 0.00669342162296594323

const clamp = (value, min, max) => Math.max(min, Math.min(max, value))

export function yFromLat(lat) {
  const clamped = clamp(Number(lat), -MAX_MERCATOR_LAT, MAX_MERCATOR_LAT)
  return (1 - Math.asinh(Math.tan(clamped * Math.PI / 180)) / Math.PI) / 2
}

function outOfChina(lon, lat) {
  return lon < 72.004 || lon > 137.8347 || lat < 0.8293 || lat > 55.8271
}

function transformLat(x, y) {
  let ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * Math.sqrt(Math.abs(x))
  ret += (20.0 * Math.sin(6.0 * x * Math.PI) + 20.0 * Math.sin(2.0 * x * Math.PI)) * 2.0 / 3.0
  ret += (20.0 * Math.sin(y * Math.PI) + 40.0 * Math.sin(y / 3.0 * Math.PI)) * 2.0 / 3.0
  ret += (160.0 * Math.sin(y / 12.0 * Math.PI) + 320.0 * Math.sin(y * Math.PI / 30.0)) * 2.0 / 3.0
  return ret
}

function transformLon(x, y) {
  let ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * Math.sqrt(Math.abs(x))
  ret += (20.0 * Math.sin(6.0 * x * Math.PI) + 20.0 * Math.sin(2.0 * x * Math.PI)) * 2.0 / 3.0
  ret += (20.0 * Math.sin(x * Math.PI) + 40.0 * Math.sin(x / 3.0 * Math.PI)) * 2.0 / 3.0
  ret += (150.0 * Math.sin(x / 12.0 * Math.PI) + 300.0 * Math.sin(x / 30.0 * Math.PI)) * 2.0 / 3.0
  return ret
}

// WGS84 -> GCJ-02（国境范围内按标准偏移公式；范围外原样返回）。
// 仅用于把画布上的 WGS84 位置换算到 GCJ-02 图源上的取图位置。
export function wgs84ToGcj02(lon, lat) {
  if (!Number.isFinite(lon) || !Number.isFinite(lat)) return [lon, lat]
  if (outOfChina(lon, lat)) return [lon, lat]
  let dLat = transformLat(lon - 105.0, lat - 35.0)
  let dLon = transformLon(lon - 105.0, lat - 35.0)
  const radLat = lat / 180.0 * Math.PI
  let magic = Math.sin(radLat)
  magic = 1 - GCJ_EE * magic * magic
  const sqrtMagic = Math.sqrt(magic)
  dLat = (dLat * 180.0) / ((GCJ_A * (1 - GCJ_EE)) / (magic * sqrtMagic) * Math.PI)
  dLon = (dLon * 180.0) / (GCJ_A / sqrtMagic * Math.cos(radLat) * Math.PI)
  return [lon + dLon, lat + dLat]
}

export function sourceDatum(source) {
  return source?.datum === 'gcj02' ? 'gcj02' : 'wgs84'
}
