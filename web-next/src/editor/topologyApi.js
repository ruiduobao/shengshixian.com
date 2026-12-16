export async function loadLayer(year, level, province, signal) {
  const params = new URLSearchParams({ year: String(year ?? ''), level: String(level ?? ''), province: String(province ?? '') })
  const response = await fetch(`/api/topology?${params}`, {
    headers: { Accept: 'application/json' }, credentials: 'same-origin', signal
  })
  if (!response.ok) throw new Error(`加载拓扑图层失败（HTTP ${response.status}）`)
  const data = await response.json()
  if (!data || data.type !== 'FeatureCollection' || !Array.isArray(data.features)) {
    throw new Error('拓扑图层返回的 GeoJSON 格式不正确。')
  }
  return data.features
}
